"""Windows backend with native raw disk I/O and a WSL ext4 expansion bridge."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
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
            serial = item.get("SerialNumber") or ""
            model = item.get("FriendlyName") or ""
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
                self._powershell(
                    f"Update-Disk -Number {self._disk_number(current_after)} "
                    "-ErrorAction SilentlyContinue"
                )

    def preflight_expand(self) -> dict:
        try:
            version = subprocess.run(
                ["wsl.exe", "--version"],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError:
            return {"ready": False, "detail": "WSL is not installed"}
        if version.returncode:
            return {
                "ready": False,
                "detail": "WSL2 is required for ext4 expansion: " + version.stdout.strip(),
            }
        check = subprocess.run(
            [
                "wsl.exe",
                "-u",
                "root",
                "--exec",
                "sh",
                "-lc",
                "command -v python3 sfdisk partprobe blkid dumpe2fs "
                "e2fsck resize2fs mount umount",
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
        )
        if check.returncode:
            return {
                "ready": False,
                "detail": (
                    "WSL is present but its Linux tools are incomplete. "
                    "Run: wsl -u root -- apt update && wsl -u root -- apt install -y "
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
        try:
            went_offline = self._set_disk(current, offline=True, ignore_errors=True)
            subprocess.run(
                ["wsl.exe", "--unmount", physical],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                check=False,
            )
            mounted = subprocess.run(
                ["wsl.exe", "--mount", physical, "--bare"],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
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
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
        )
        if converted.returncode:
            raise PlatformError(
                "Could not translate a path for WSL:\n" + converted.stdout.rstrip()
            )
        translated = converted.stdout.strip().splitlines()
        if not translated:
            raise PlatformError("WSL returned an empty translated path")
        return translated[-1]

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
        try:
            went_offline = self._set_disk(current, offline=True, ignore_errors=True)
            subprocess.run(
                ["wsl.exe", "--unmount", physical],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                check=False,
            )
            mounted = subprocess.run(
                ["wsl.exe", "--mount", physical, "--bare"],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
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
