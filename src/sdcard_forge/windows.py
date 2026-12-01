"""Windows backend with native raw disk I/O and a WSL ext4 expansion bridge."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
from typing import Callable

from .backend import Backend
from .errors import PlatformError, SafetyError, SdForgeError, VerificationError
from .image import CHUNK, SECTOR, file_fingerprint, parse_mbr
from .journal import Progress
from .model import Device, ImageLayout, PartitionView
from .tree import scan_tree


INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_BEGIN = 0
FILE_FLAG_WRITE_THROUGH = 0x80000000
FILE_FLAG_NO_BUFFERING = 0x20000000
FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
ERROR_ACCESS_DENIED = 5
ERROR_SHARING_VIOLATION = 32
IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_UNLOCK_VOLUME = 0x0009001C
FSCTL_DISMOUNT_VOLUME = 0x00090020


def _clean_disk_text(value: object) -> str:
    """Strip non-printable ASCII control characters (e.g. '\\x01' on some SD readers) and outer spaces."""
    text = str(value or "")
    return "".join(ch for ch in text if ch >= " " and ch != "\x7f").strip()


def _read_exact(stream, size: int) -> bytes:
    """Read exactly `size` bytes from a binary stream, or return fewer only at EOF."""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        data = stream.read(remaining)
        if not data:
            break
        chunks.append(data)
        remaining -= len(data)
    return b"".join(chunks)


def _aligned_buffer(size: int, alignment: int = 4096):
    """Allocate a sector/page-aligned ctypes buffer required by FILE_FLAG_NO_BUFFERING."""
    backing = bytearray(size + alignment)
    base_array = (ctypes.c_char * len(backing)).from_buffer(backing)
    offset = (-ctypes.addressof(base_array)) % alignment
    del base_array
    buf = (ctypes.c_char * size).from_buffer(backing, offset)
    view = memoryview(backing)[offset : offset + size]
    return backing, buf, view


class WindowsBackend(Backend):
    name = "windows"

    def __init__(self) -> None:
        if os.name != "nt":
            raise PlatformError("WindowsBackend can only run on Windows")
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        self.kernel32.CreateFileW.restype = wintypes.HANDLE
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel32.CloseHandle.restype = wintypes.BOOL
        self.kernel32.SetFilePointerEx.argtypes = [
            wintypes.HANDLE,
            ctypes.c_longlong,
            ctypes.POINTER(ctypes.c_longlong),
            wintypes.DWORD,
        ]
        self.kernel32.SetFilePointerEx.restype = wintypes.BOOL
        self.kernel32.ReadFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        self.kernel32.ReadFile.restype = wintypes.BOOL
        self.kernel32.WriteFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        self.kernel32.WriteFile.restype = wintypes.BOOL
        self.kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
        self.kernel32.FlushFileBuffers.restype = wintypes.BOOL
        self.kernel32.GetFileSizeEx.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_longlong),
        ]
        self.kernel32.GetFileSizeEx.restype = wintypes.BOOL
        self.kernel32.DeviceIoControl.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        self.kernel32.DeviceIoControl.restype = wintypes.BOOL

    def is_admin(self) -> bool:
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    def require_admin(self) -> None:
        if not self.is_admin():
            raise SafetyError(
                "Windows raw disk writes require Administrator. "
                "Right-click PowerShell/Terminal, choose Run as administrator, then retry."
            )

    def _powershell_json(self, script: str) -> object:
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
                "$OutputEncoding=[Console]::OutputEncoding; "
                "$ProgressPreference='SilentlyContinue'; " + script,
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
        )
        if completed.returncode:
            raise SdForgeError(
                "PowerShell failed:\n" + completed.stdout.rstrip()
            )
        payload = completed.stdout.strip().lstrip("\ufeff")
        if not payload:
            return []
        try:
            return json.loads(payload)
        except json.JSONDecodeError as error:
            raise PlatformError(
                "Unexpected PowerShell output:\n" + payload
            ) from error

    def _powershell(self, script: str) -> str:
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
                "$OutputEncoding=[Console]::OutputEncoding; "
                "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; "
                + script,
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
        )
        if completed.returncode:
            raise SdForgeError(
                "PowerShell failed:\n" + completed.stdout.rstrip()
            )
        return completed.stdout

    def list_devices(self) -> list[Device]:
        payload = self._powershell_json(
            """
            $result = @(Get-Disk | ForEach-Object {
              $d = $_
              $parts = @(Get-Partition -DiskNumber $d.Number -ErrorAction SilentlyContinue)
              $mounts = @($parts | Where-Object DriveLetter | ForEach-Object {
                ([char]$_.DriveLetter) + ':'
              })
              [pscustomobject]@{
                Number = [int]$d.Number
                FriendlyName = [string]$d.FriendlyName
                SerialNumber = ([string]$d.SerialNumber).Trim()
                Size = [int64]$d.Size
                BusType = [string]$d.BusType
                IsSystem = [bool]$d.IsSystem
                IsBoot = [bool]$d.IsBoot
                IsReadOnly = [bool]$d.IsReadOnly
                OperationalStatus = [string]$d.OperationalStatus
                Partitions = @($parts | ForEach-Object { [int]$_.PartitionNumber })
                Mountpoints = @($mounts)
              }
            })
            ConvertTo-Json -InputObject $result -Compress -Depth 5
            """
        )
        if isinstance(payload, dict):
            payload = [payload]
        if not isinstance(payload, list):
            raise PlatformError("Get-Disk returned an unexpected data shape")
        devices = []
        for item in payload:
            serial = _clean_disk_text(item.get("SerialNumber"))
            model = _clean_disk_text(item.get("FriendlyName"))
            identity = f"windows:{serial}|{item['Size']}|{model}"
            bus = (item.get("BusType") or "").lower() or None
            devices.append(
                Device(
                    id=identity,
                    path=rf"\\.\PhysicalDrive{item['Number']}",
                    size=int(item["Size"]),
                    platform="windows",
                    bus=bus,
                    model=model or None,
                    serial=serial or None,
                    removable=bus in {"usb", "sd", "mmc", "sdbus"},
                    system_disk=bool(item.get("IsSystem") or item.get("IsBoot")),
                    mountpoints=tuple(item.get("Mountpoints") or []),
                    partitions=tuple(
                        str(number) for number in (item.get("Partitions") or [])
                    ),
                )
            )
        return devices

    def refresh_device(self, identity: str) -> Device:
        matches = [dev for dev in self.list_devices() if dev.id == identity]
        if len(matches) != 1:
            raise SafetyError(
                "The selected card is no longer uniquely present; inspect and reconnect it."
            )
        if matches[0].system_disk:
            raise SafetyError("Refusing to operate on the Windows system/boot disk")
        return matches[0]

    def _set_disk(
        self,
        device: Device,
        *,
        offline: bool | None = None,
        ignore_errors: bool = False,
    ) -> bool:
        number = self._disk_number(device)
        commands = [
            "$ErrorActionPreference='Stop'",
            "$ProgressPreference='SilentlyContinue'",
            f"Set-Disk -Number {number} -IsReadOnly $false -ErrorAction SilentlyContinue",
        ]
        if offline is not None:
            commands.append(
                f"Set-Disk -Number {number} -IsOffline "
                + ("$true" if offline else "$false")
            )
        try:
            self._powershell("; ".join(commands))
            return True
        except SdForgeError:
            if ignore_errors:
                return False
            raise

    @staticmethod
    def _disk_number(device: Device) -> int:
        prefix = "PhysicalDrive"
        name = device.path.rstrip("\\").rsplit("\\", 1)[-1]
        if not name.startswith(prefix):
            raise SafetyError(f"Invalid Windows physical disk path: {device.path}")
        try:
            return int(name[len(prefix) :])
        except ValueError as error:
            raise SafetyError(
                f"Invalid Windows physical disk path: {device.path}"
            ) from error

    def _volume_device_paths(self, device: Device) -> list[str]:
        number = self._disk_number(device)
        try:
            payload = self._powershell_json(
                f"""
                $paths = @()
                $parts = @(Get-Partition -DiskNumber {number} -ErrorAction SilentlyContinue)
                foreach ($p in $parts) {{
                  if ($p.DriveLetter) {{
                    $paths += ('\\\\.\\' + ([char]$p.DriveLetter) + ':')
                  }}
                  $vol = $p | Get-Volume -ErrorAction SilentlyContinue
                  if ($vol -and $vol.UniqueId) {{
                    $paths += ($vol.UniqueId.TrimEnd('\\'))
                  }}
                }}
                ConvertTo-Json -InputObject @($paths | Select-Object -Unique) -Compress
                """
            )
        except SdForgeError:
            payload = []
        if isinstance(payload, str):
            paths = [payload]
        elif isinstance(payload, list):
            paths = [str(item) for item in payload if item]
        else:
            paths = []
        for mount in device.mountpoints:
            letter = mount.rstrip("\\/")
            if letter:
                candidate = rf"\\.\{letter}"
                if candidate not in paths:
                    paths.append(candidate)
        return paths

    def _lock_and_dismount_volumes(self, device: Device) -> list[int]:
        handles: list[int] = []
        for vol_path in self._volume_device_paths(device):
            handle = self.kernel32.CreateFileW(
                vol_path,
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            if handle == INVALID_HANDLE_VALUE or handle is None:
                continue
            returned = wintypes.DWORD()
            locked = self.kernel32.DeviceIoControl(
                handle, FSCTL_LOCK_VOLUME, None, 0, None, 0, ctypes.byref(returned), None
            )
            dismounted = self.kernel32.DeviceIoControl(
                handle,
                FSCTL_DISMOUNT_VOLUME,
                None,
                0,
                None,
                0,
                ctypes.byref(returned),
                None,
            )
            if locked or dismounted:
                handles.append(handle)
            else:
                self.kernel32.CloseHandle(handle)
        return handles

    def _release_volume_handles(self, handles: list[int]) -> None:
        returned = wintypes.DWORD()
        for handle in handles:
            try:
                self.kernel32.DeviceIoControl(
                    handle,
                    FSCTL_UNLOCK_VOLUME,
                    None,
                    0,
                    None,
                    0,
                    ctypes.byref(returned),
                    None,
                )
            finally:
                self.kernel32.CloseHandle(handle)

    def prepare_write(self, device: Device) -> None:
        self.require_admin()
        current = self.refresh_device(device.id)
        # Removable SD/USB disks on Windows often reject Set-Disk -IsOffline; fall back
        # to FSCTL_LOCK_VOLUME + FSCTL_DISMOUNT_VOLUME inside flash().
        self._set_disk(current, offline=True, ignore_errors=True)

    def _read_raw_at(self, path: str, offset: int, size: int) -> bytes:
        handle = self._open_readonly(path)
        try:
            self._seek(handle, offset)
            remaining = size
            chunks = []
            buffer = ctypes.create_string_buffer(CHUNK)
            while remaining:
                amount = min(CHUNK, remaining)
                data = self._read_buffer(handle, buffer, amount)
                chunks.append(data)
                remaining -= len(data)
            return b"".join(chunks)
        finally:
            self.kernel32.CloseHandle(handle)

    def _open_readonly(self, path: str) -> int:
        handle = self.kernel32.CreateFileW(
            path,
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_SEQUENTIAL_SCAN,
            None,
        )
        if handle == INVALID_HANDLE_VALUE or handle is None:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def inspect_layout(self, device: Device) -> ImageLayout:
        mbr = self._read_raw_at(device.path, 0, SECTOR)
        parsed = parse_mbr(mbr, device.size)
        partitions = tuple(
            PartitionView(
                number=part.index + 1,
                node=rf"{device.path}\Partition{part.index + 1}",
                start_sector=part.start,
                sectors=part.sectors,
                type_id=part.type_id,
                bootable=part.bootable,
            )
            for part in parsed.partitions
        )
        return ImageLayout(
            disk_id=f"0x{parsed.disk_id:08x}",
            partitions=partitions,
        )

    def open_read(self, device: Device, partition: int | None = None):
        current = self.refresh_device(device.id)
        offset = 0
        length = None
        if partition is not None:
            layout = self.inspect_layout(current)
            target = next(
                (part for part in layout.partitions if part.number == partition),
                None,
            )
            if target is None or target.start_sector is None:
                raise SafetyError(f"Partition {partition} does not exist")
            offset = target.start_sector * SECTOR
            length = target.sectors * SECTOR
        handle = self._open_readonly(current.path)
        return WindowsRawReader(self, handle, offset, length)

    def hash_partition(self, device: Device, partition: int) -> str:
        digest = hashlib.sha256()
        with self.open_read(device, partition) as handle:
            while data := handle.read(CHUNK):
                digest.update(data)
        return digest.hexdigest()

    def _raw_size_handle(self, handle: int) -> int:
        result = ctypes.c_longlong()
        returned = wintypes.DWORD()
        if self.kernel32.DeviceIoControl(
            handle,
            IOCTL_DISK_GET_LENGTH_INFO,
            None,
            0,
            ctypes.byref(result),
            ctypes.sizeof(result),
            ctypes.byref(returned),
            None,
        ):
            return int(result.value)
        if self.kernel32.GetFileSizeEx(handle, ctypes.byref(result)):
            return int(result.value)
        raise ctypes.WinError(ctypes.get_last_error())

    def _open(self, path: str) -> int:
        handle = self.kernel32.CreateFileW(
            path,
            GENERIC_READ | GENERIC_WRITE,
            0,
            None,
            OPEN_EXISTING,
            FILE_FLAG_NO_BUFFERING | FILE_FLAG_WRITE_THROUGH,
            None,
        )
        if handle == INVALID_HANDLE_VALUE or handle is None:
            error = ctypes.get_last_error()
            if error in (ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION):
                raise SafetyError(
                    "Windows could not lock the disk. Close Explorer and any app using "
                    "the card, make sure the disk is not in use, and retry as Administrator."
                )
            raise ctypes.WinError(error)
        return handle

    def _seek(self, handle: int, position: int) -> None:
        result = ctypes.c_longlong()
        if not self.kernel32.SetFilePointerEx(
            handle, position, ctypes.byref(result), FILE_BEGIN
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    def _write_buffer(self, handle: int, buffer, size: int) -> None:
        written = wintypes.DWORD()
        if not self.kernel32.WriteFile(
            handle, buffer, size, ctypes.byref(written), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if written.value != size:
            raise SdForgeError(
                f"Incomplete Windows write: {written.value}/{size} bytes"
            )

    def _read_buffer(self, handle: int, buffer, size: int) -> bytes:
        read = wintypes.DWORD()
        if not self.kernel32.ReadFile(
            handle, buffer, size, ctypes.byref(read), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if read.value <= 0:
            raise SdForgeError("Unexpected end of Windows disk readback")
        return bytes(buffer[: read.value])

    def flash(
        self,
        device: Device,
        image: Path,
        sha256: str,
        log: Callable[[str], None],
    ) -> None:
        self.require_admin()
        current = self.refresh_device(device.id)
        volume_handles = self._lock_and_dismount_volumes(current)
        went_offline = self._set_disk(current, offline=True, ignore_errors=True)
        handle = None
        try:
            handle = self._open(current.path)
            if self._raw_size_handle(handle) != current.size:
                raise SafetyError("Windows raw disk size differs from the inspected target")
            self._seek(handle, 0)
            before_fingerprint = None
            after_fingerprint = None
            backing, aligned_buf, aligned_view = _aligned_buffer(CHUNK)
            try:
                with image.open("rb", buffering=0) as source:
                    before = os.fstat(source.fileno())
                    before_fingerprint = file_fingerprint(before)
                    total = before.st_size
                    if total == 0 or total % SECTOR:
                        raise SdForgeError("Image size must be a nonzero multiple of 512 bytes")
                    log("WRITE_STARTED")
                    written_digest = hashlib.sha256()
                    written = 0
                    progress = Progress("WRITE", total, log)
                    while data := source.read(CHUNK):
                        if len(data) % SECTOR:
                            raise SdForgeError("Unaligned source read")
                        aligned_view[: len(data)] = data
                        self._write_buffer(handle, aligned_buf, len(data))
                        written_digest.update(data)
                        written += len(data)
                        progress.add(len(data))
                    after_fingerprint = file_fingerprint(os.fstat(source.fileno()))
                if not self.kernel32.FlushFileBuffers(handle):
                    raise ctypes.WinError(ctypes.get_last_error())
                if written != total or written_digest.hexdigest() != sha256:
                    raise VerificationError(
                        "The source image changed or was shortened while writing"
                    )
                if before_fingerprint != after_fingerprint:
                    raise VerificationError("The source image metadata changed while writing")
                log("WRITE_FLUSHED")
                log("VERIFY_STARTED")
                self._seek(handle, 0)
                digest = hashlib.sha256()
                progress = Progress("VERIFY", total, log)
                remaining = total
                while remaining:
                    size = min(CHUNK, remaining)
                    data = self._read_buffer(handle, aligned_buf, size)
                    digest.update(data)
                    progress.add(len(data))
                    remaining -= len(data)
                actual = digest.hexdigest()
                log(f"READBACK_SHA256: {actual}")
                if actual != sha256:
                    raise VerificationError("Readback does not match the source image")
            finally:
                aligned_view.release()
                del aligned_buf
                del backing
        finally:
            if handle not in (None, INVALID_HANDLE_VALUE):
                self.kernel32.CloseHandle(handle)
            self._release_volume_handles(volume_handles)
            try:
                current_after = self.refresh_device(device.id)
            except SafetyError:
                pass
            else:
                if went_offline:
                    self._set_disk(current_after, offline=False, ignore_errors=True)

    @staticmethod
    def _wsl_env() -> dict[str, str]:
        env = dict(os.environ)
        env["WSL_UTF8"] = "1"
        return env

    def preflight_expand(self) -> dict:
        wsl_env = self._wsl_env()
        try:
            version = subprocess.run(
                ["wsl.exe", "--version"],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                env=wsl_env,
            )
        except FileNotFoundError:
            return {"ready": False, "detail": "WSL is not installed"}
        if version.returncode:
            return {
                "ready": False,
                "detail": "WSL2 is required for ext4 expansion: " + version.stdout.strip(),
            }
        # POSIX sh (e.g. dash on Ubuntu) only checks the first operand of
        # `command -v a b ...`, so loop explicitly over every required tool.
        required = (
            "python3",
            "losetup",
            "sfdisk",
            "partprobe",
            "blkid",
            "dumpe2fs",
            "e2fsck",
            "resize2fs",
            "mount",
            "umount",
        )
        check_script = (
            'missing=""; '
            f'for cmd in {" ".join(required)}; do '
            'command -v "$cmd" >/dev/null 2>&1 || missing="$missing $cmd"; '
            "done; "
            'if [ -n "$missing" ]; then '
            'printf "MISSING:%s\\n" "$missing"; exit 1; '
            "fi"
        )
        check = subprocess.run(
            [
                "wsl.exe",
                "-u",
                "root",
                "--exec",
                "sh",
                "-lc",
                check_script,
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            env=wsl_env,
        )
        if check.returncode:
            missing_line = next(
                (
                    line.removeprefix("MISSING:").strip()
                    for line in check.stdout.splitlines()
                    if line.startswith("MISSING:")
                ),
                None,
            )
            if missing_line:
                return {
                    "ready": False,
                    "detail": (
                        f"WSL is present but missing Linux tools ({missing_line}). "
                        "Run: wsl -u root -- apt update && wsl -u root -- apt install -y "
                        "python3 util-linux parted fdisk e2fsprogs"
                    ),
                }
            detail_msg = (check.stderr or check.stdout).strip()
            return {
                "ready": False,
                "detail": (
                    "WSL is present but its Linux environment is not ready"
                    + (f": {detail_msg}" if detail_msg else ".")
                    + " Run: wsl -u root -- apt update && wsl -u root -- apt install -y "
                    "python3 util-linux parted fdisk e2fsprogs"
                ),
            }
        return {
            "ready": True,
            "detail": "WSL2 raw-disk mounting and e2fsprogs are available.",
        }

    def _run_wsl_streaming(
        self, command: list[str], log: Callable[[str], None]
    ) -> tuple[int, list[str]]:
        lines: list[str] = []
        with subprocess.Popen(
            command,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            env=self._wsl_env(),
        ) as proc:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                lines.append(line)
                if line:
                    log(line)
            returncode = proc.wait()
        return returncode, lines

    def expand(
        self, device: Device, image_sha256: str, log: Callable[[str], None]
    ) -> dict:
        self.require_admin()
        preflight = self.preflight_expand()
        if not preflight["ready"]:
            raise PlatformError(preflight["detail"])
        current = self.refresh_device(device.id)
        number = self._disk_number(current)
        physical = rf"\\.\PHYSICALDRIVE{number}"
        script = Path(__file__).resolve().parent / "scripts" / "windows_wsl_expand.py"
        expected_disk_id = None
        try:
            expected_disk_id = self.inspect_layout(current).disk_id
        except Exception:
            expected_disk_id = None
        went_offline = False
        wsl_env = self._wsl_env()
        try:
            went_offline = self._set_disk(current, offline=True, ignore_errors=True)
            subprocess.run(
                ["wsl.exe", "--unmount", physical],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                env=wsl_env,
                check=False,
            )
            mounted = subprocess.run(
                ["wsl.exe", "--mount", physical, "--bare"],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                env=wsl_env,
            )
            if mounted.returncode:
                raise PlatformError(
                    "WSL could not attach the card raw (note: some USB/SD card readers "
                    "are rejected by `wsl --mount` on Windows; see docs/windows.md):\n"
                    + mounted.stdout.rstrip()
                )
            linux_script = self._translate_wsl_path(script)
            command = [
                "wsl.exe",
                "-u",
                "root",
                "--exec",
                "python3",
                linux_script,
                "--size-bytes",
                str(current.size),
            ]
            if expected_disk_id:
                command.extend(["--expected-disk-id", expected_disk_id])
            returncode, lines = self._run_wsl_streaming(command, log)
            if returncode:
                raise PlatformError("WSL ext4 expansion failed")
            markers = [
                line.removeprefix("WSL_EXPANSION_RESULT: ")
                for line in lines
                if line.startswith("WSL_EXPANSION_RESULT: ")
            ]
            if not markers:
                raise VerificationError("WSL returned no expansion result")
            report = json.loads(markers[-1])
            report["image_sha256"] = image_sha256
            report["device_id"] = current.id
            report["all_sd_filesystems_unmounted"] = True
            if report.get("unallocated_tail_bytes") != 0:
                raise VerificationError("Card has unallocated tail space")
            if "EXPANSION_VERIFIED" not in lines:
                log("EXPANSION_VERIFIED")
            return report
        finally:
            subprocess.run(
                ["wsl.exe", "--unmount", physical],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                env=wsl_env,
                check=False,
            )
            try:
                current_after = self.refresh_device(current.id)
            except SafetyError:
                pass
            else:
                if went_offline:
                    self._set_disk(current_after, offline=False, ignore_errors=True)
                self._powershell(
                    f"Update-Disk -Number {self._disk_number(current_after)} "
                    "-ErrorAction SilentlyContinue"
                )

    def _translate_wsl_path(self, path: Path) -> str:
        converted = subprocess.run(
            ["wsl.exe", "-u", "root", "--exec", "wslpath", "-a", str(path)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            env=self._wsl_env(),
        )
        if converted.returncode:
            detail = (converted.stderr or converted.stdout).rstrip()
            raise PlatformError(
                "Could not translate a path for WSL:\n" + detail
            )
        translated = [line for line in converted.stdout.splitlines() if line.strip()]
        if not translated:
            raise PlatformError("WSL returned an empty translated path")
        return translated[-1].strip()

    def install_tree(
        self,
        device: Device,
        source: Path,
        destination: str,
        log: Callable[[str], None],
        expected_digest: str,
    ) -> dict:
        self.require_admin()
        preflight = self.preflight_expand()
        if not preflight["ready"]:
            raise PlatformError(preflight["detail"])
        current = self.refresh_device(device.id)
        physical = rf"\\.\PHYSICALDRIVE{self._disk_number(current)}"
        script = Path(__file__).resolve().parent / "scripts" / "windows_wsl_install_tree.py"
        if not source.is_dir():
            raise SafetyError(f"Copy source is not a directory: {source}")
        # Verify the source tree on Windows against the planned digest, then pass the
        # OS-independent portable_digest into WSL so NTFS vs DrvFs mode differences do not fail.
        win_manifest = scan_tree(source, log)
        if win_manifest.digest != expected_digest:
            raise VerificationError(
                "Copy source changed after preflight: "
                f"expected tree SHA-256 {expected_digest}, got {win_manifest.digest}"
            )
        expected_disk_id = None
        try:
            expected_disk_id = self.inspect_layout(current).disk_id
        except Exception:
            expected_disk_id = None
        went_offline = False
        wsl_env = self._wsl_env()
        try:
            went_offline = self._set_disk(current, offline=True, ignore_errors=True)
            subprocess.run(
                ["wsl.exe", "--unmount", physical],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                env=wsl_env,
                check=False,
            )
            mounted = subprocess.run(
                ["wsl.exe", "--mount", physical, "--bare"],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                env=wsl_env,
            )
            if mounted.returncode:
                raise PlatformError(
                    "WSL could not attach the card raw:\n" + mounted.stdout.rstrip()
                )
            linux_script = self._translate_wsl_path(script)
            linux_source = self._translate_wsl_path(source)
            command = [
                "wsl.exe",
                "-u",
                "root",
                "--exec",
                "python3",
                linux_script,
                "--size-bytes",
                str(current.size),
                "--source",
                linux_source,
                "--destination",
                destination,
                "--expected-portable-digest",
                win_manifest.portable_digest,
            ]
            if expected_disk_id:
                command.extend(["--expected-disk-id", expected_disk_id])
            returncode, lines = self._run_wsl_streaming(command, log)
            if returncode:
                raise PlatformError("WSL directory copy failed")
            markers = [
                line.removeprefix("WSL_COPY_RESULT: ")
                for line in lines
                if line.startswith("WSL_COPY_RESULT: ")
            ]
            if not markers:
                raise VerificationError("WSL returned no directory-copy result")
            report = json.loads(markers[-1])
            report["device_id"] = current.id
            report["all_sd_filesystems_unmounted"] = True
            return report
        finally:
            subprocess.run(
                ["wsl.exe", "--unmount", physical],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                env=wsl_env,
                check=False,
            )
            try:
                current_after = self.refresh_device(current.id)
            except SafetyError:
                pass
            else:
                if went_offline:
                    self._set_disk(current_after, offline=False, ignore_errors=True)
                self._powershell(
                    f"Update-Disk -Number {self._disk_number(current_after)} "
                    "-ErrorAction SilentlyContinue"
                )

    def should_use_offline_stage(self, device: Device) -> bool:
        """Probe whether `wsl --mount --bare` supports this card; if rejected, use WSL2 loop staging."""
        self.require_admin()
        current = self.refresh_device(device.id)
        physical = rf"\\.\PHYSICALDRIVE{self._disk_number(current)}"
        wsl_env = self._wsl_env()
        subprocess.run(
            ["wsl.exe", "--unmount", physical],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            env=wsl_env,
            check=False,
        )
        probe = subprocess.run(
            ["wsl.exe", "--mount", physical, "--bare"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            env=wsl_env,
        )
        if probe.returncode == 0:
            subprocess.run(
                ["wsl.exe", "--unmount", physical],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                env=wsl_env,
                check=False,
            )
            return False
        return True

    def _write_and_verify_staged_extents(
        self,
        device: Device,
        linux_script: str,
        manifest_path: str,
        total_write_bytes: int,
        log: Callable[[str], None],
    ) -> list[tuple[int, int, str]]:
        current = self.refresh_device(device.id)
        volume_handles = self._lock_and_dismount_volumes(current)
        went_offline = self._set_disk(current, offline=True, ignore_errors=True)
        handle = None
        written_extents: list[tuple[int, int, str]] = []
        wsl_env = self._wsl_env()
        try:
            handle = self._open(current.path)
            if self._raw_size_handle(handle) != current.size:
                raise SafetyError("Windows raw disk size differs from the inspected target")
            backing, aligned_buf, aligned_view = _aligned_buffer(CHUNK)
            try:
                log("WRITE_STARTED")
                progress = Progress("WRITE", total_write_bytes, log)
                stream_proc = subprocess.Popen(
                    [
                        "wsl.exe",
                        "-u",
                        "root",
                        "--exec",
                        "python3",
                        linux_script,
                        "stream",
                        "--manifest",
                        manifest_path,
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=wsl_env,
                )
                try:
                    assert stream_proc.stdout is not None
                    assert stream_proc.stderr is not None
                    while True:
                        header = _read_exact(stream_proc.stdout, 48)
                        if len(header) != 48:
                            raise PlatformError("WSL extent stream ended unexpectedly")
                        offset, length, sha_bytes = struct.unpack("<QQ32s", header)
                        if length == 0:
                            break
                        if offset % SECTOR or length % SECTOR or offset + length > current.size:
                            raise SafetyError(
                                f"Unaligned or out-of-bounds staged extent: offset={offset}, length={length}"
                            )
                        expected_sha = sha_bytes.hex()
                        self._seek(handle, offset)
                        digest = hashlib.sha256()
                        rem = length
                        while rem > 0:
                            amount = min(CHUNK, rem)
                            data = _read_exact(stream_proc.stdout, amount)
                            if len(data) != amount:
                                raise PlatformError("Truncated WSL extent payload")
                            aligned_view[:amount] = data
                            self._write_buffer(handle, aligned_buf, amount)
                            digest.update(data)
                            progress.add(amount)
                            rem -= amount
                        if digest.hexdigest() != expected_sha:
                            raise VerificationError(
                                f"Staged extent stream corrupted at offset {offset}"
                            )
                        written_extents.append((offset, length, expected_sha))
                    stderr_bytes = stream_proc.stderr.read()
                    rc = stream_proc.wait()
                    if rc != 0:
                        detail = stderr_bytes.decode("utf-8", errors="replace").strip()
                        raise PlatformError(f"WSL extent stream failed ({rc}): {detail}")
                finally:
                    if stream_proc.poll() is None:
                        stream_proc.kill()
                        stream_proc.wait()

                if not written_extents:
                    raise VerificationError("No extents were written from WSL staged image")
                if not self.kernel32.FlushFileBuffers(handle):
                    raise ctypes.WinError(ctypes.get_last_error())
                log("WRITE_FLUSHED")
                log("VERIFY_STARTED")
                verify_total = sum(length for _offset, length, _sha in written_extents)
                verify_progress = Progress("VERIFY", verify_total, log)
                for offset, length, expected_sha in written_extents:
                    self._seek(handle, offset)
                    digest = hashlib.sha256()
                    rem = length
                    while rem > 0:
                        amount = min(CHUNK, rem)
                        data = self._read_buffer(handle, aligned_buf, amount)
                        digest.update(data)
                        verify_progress.add(len(data))
                        rem -= len(data)
                    actual_sha = digest.hexdigest()
                    if actual_sha != expected_sha:
                        raise VerificationError(
                            f"Readback mismatch at offset {offset} ({length} bytes): "
                            f"expected {expected_sha}, got {actual_sha}"
                        )
                log(
                    f"ALL_EXTENTS_READBACK_VERIFIED: {len(written_extents)} extents, "
                    f"{verify_total} bytes"
                )
            finally:
                aligned_view.release()
                del aligned_buf
                del backing
        finally:
            if handle not in (None, INVALID_HANDLE_VALUE):
                self.kernel32.CloseHandle(handle)
            self._release_volume_handles(volume_handles)
            try:
                current_after = self.refresh_device(device.id)
            except SafetyError:
                pass
            else:
                if went_offline:
                    self._set_disk(current_after, offline=False, ignore_errors=True)
                self._powershell(
                    f"Update-Disk -Number {self._disk_number(current_after)} "
                    "-ErrorAction SilentlyContinue"
                )
        return written_extents

    def flash_and_expand_offline(
        self,
        device: Device,
        image: Path,
        image_sha256: str,
        journal,
        *,
        copy_source: Path | None = None,
        copy_destination: str = "/root/bishe",
        copy_digest: str | None = None,
    ) -> dict:
        """Expand (and optionally copy) inside a WSL2 loop image, then flash & verify extents raw."""
        self.require_admin()
        preflight = self.preflight_expand()
        if not preflight["ready"]:
            raise PlatformError(preflight["detail"])
        current = self.refresh_device(device.id)
        script = Path(__file__).resolve().parent / "scripts" / "windows_wsl_stage_card.py"
        linux_script = self._translate_wsl_path(script)
        linux_image = self._translate_wsl_path(image.resolve())

        portable_digest: str | None = None
        linux_copy_source: str | None = None
        if copy_source is not None:
            if not copy_source.is_dir():
                raise SafetyError(f"Copy source is not a directory: {copy_source}")
            win_manifest = scan_tree(copy_source, journal.log)
            if copy_digest and win_manifest.digest != copy_digest:
                raise VerificationError(
                    "Copy source changed after preflight: "
                    f"expected tree SHA-256 {copy_digest}, got {win_manifest.digest}"
                )
            portable_digest = win_manifest.portable_digest
            linux_copy_source = self._translate_wsl_path(copy_source.resolve())

        journal.log(
            "WSL_RAW_MOUNT_UNAVAILABLE: using WSL2 loop-image offline expand/copy + Windows extent flash"
        )
        journal.stage("expand")
        prepare_cmd = [
            "wsl.exe",
            "-u",
            "root",
            "--exec",
            "python3",
            linux_script,
            "prepare",
            "--image",
            linux_image,
            "--image-sha256",
            image_sha256,
            "--size-bytes",
            str(current.size),
        ]
        if linux_copy_source and portable_digest:
            prepare_cmd.extend(
                [
                    "--copy-source",
                    linux_copy_source,
                    "--copy-destination",
                    copy_destination,
                    "--expected-portable-digest",
                    portable_digest,
                ]
            )

        stage_dir: str | None = None
        try:
            returncode, lines = self._run_wsl_streaming(prepare_cmd, journal.log)
            for line in lines:
                if line.startswith("WSL_STAGE_DIR: "):
                    stage_dir = line.removeprefix("WSL_STAGE_DIR: ").strip()
            if returncode != 0:
                raise PlatformError("WSL2 loop-image preparation failed")
            markers = [
                line.removeprefix("WSL_STAGE_RESULT: ")
                for line in lines
                if line.startswith("WSL_STAGE_RESULT: ")
            ]
            if not markers:
                raise VerificationError("WSL returned no staged image result")
            staged = json.loads(markers[-1])
            stage_dir = staged["stage_dir"]
            if staged.get("unallocated_tail_bytes") != 0:
                raise VerificationError("Card has unallocated tail space")

            journal.stage("flash")
            journal.log(f"Selected target: {current.path} ({current.id})")
            journal.log(f"Image SHA-256: {image_sha256}")
            written_extents = self._write_and_verify_staged_extents(
                current,
                linux_script,
                staged["manifest_path"],
                int(staged["total_write_bytes"]),
                journal.log,
            )
            journal.stage("readback_verified")
            journal.log("ALL_IMAGE_BYTES_READBACK_VERIFIED")
            report = {
                "device": current.path,
                "device_id": current.id,
                "card_bytes": staged["card_bytes"],
                "boot_partition_bytes": staged["boot_partition_bytes"],
                "rootfs_partition_bytes": staged["rootfs_partition_bytes"],
                "rootfs_ext4_bytes": staged["rootfs_ext4_bytes"],
                "filesystem_uuid": staged["filesystem_uuid"],
                "filesystem_state": staged["filesystem_state"],
                "disk_id": staged["disk_id"],
                "unallocated_tail_bytes": staged["unallocated_tail_bytes"],
                "image": str(image.resolve()),
                "image_sha256": image_sha256,
                "all_sd_filesystems_unmounted": True,
                "write_mode": "wsl_loop_extents",
                "written_extents": len(written_extents),
                "written_bytes": sum(length for _o, length, _s in written_extents),
            }
            if staged.get("copy") is not None:
                copy_report = dict(staged["copy"])
                copy_report["device_id"] = current.id
                report["copy"] = copy_report
                journal.write({"result": report, "copy_result": copy_report})
                journal.stage("copy_verified")
                journal.log("COPY_VERIFIED")
            else:
                journal.write({"result": report})
            journal.complete()
            return report
        finally:
            if stage_dir:
                subprocess.run(
                    [
                        "wsl.exe",
                        "-u",
                        "root",
                        "--exec",
                        "python3",
                        linux_script,
                        "cleanup",
                        "--stage-dir",
                        stage_dir,
                    ],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    encoding="utf-8",
                    errors="replace",
                    env=self._wsl_env(),
                    check=False,
                )


class WindowsRawReader:
    def __init__(
        self,
        backend: "WindowsBackend",
        handle: int,
        offset: int = 0,
        length: int | None = None,
    ):
        self.backend = backend
        self.handle = handle
        self.position = 0
        self.closed = False
        self.offset = offset
        try:
            raw_size = backend._raw_size_handle(handle)
        except BaseException:
            backend.kernel32.CloseHandle(handle)
            self.closed = True
            raise
        if not 0 <= offset <= raw_size:
            backend.kernel32.CloseHandle(handle)
            self.closed = True
            raise ValueError("Raw partition starts beyond the disk")
        available = raw_size - offset
        self.size = available if length is None else min(length, available)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def close(self):
        if not self.closed:
            self.backend.kernel32.CloseHandle(self.handle)
            self.closed = True

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            position = offset
        elif whence == 1:
            position = self.position + offset
        elif whence == 2:
            position = self.size + offset
        else:
            raise ValueError("Invalid whence")
        if not 0 <= position <= self.size:
            raise ValueError("Raw device seek outside its bounds")
        self.position = position
        return position

    def read(self, size: int = -1) -> bytes:
        if self.closed:
            raise ValueError("I/O operation on closed raw device")
        if size is None or size < 0:
            size = self.size - self.position
        size = min(size, self.size - self.position)
        if size <= 0:
            return b""
        remaining = size
        chunks = []
        buffer = ctypes.create_string_buffer(CHUNK)
        while remaining:
            amount = min(CHUNK, remaining)
            self.backend._seek(self.handle, self.offset + self.position)
            data = self.backend._read_buffer(self.handle, buffer, amount)
            chunks.append(data)
            self.position += len(data)
            remaining -= len(data)
        return b"".join(chunks)
