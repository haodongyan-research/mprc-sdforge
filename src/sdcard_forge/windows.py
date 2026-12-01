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
from .image import CHUNK, file_fingerprint, parse_mbr
from .journal import Progress
from .model import Device, ImageLayout, PartitionView


INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
FILE_BEGIN = 0
FILE_FLAG_WRITE_THROUGH = 0x80000000
FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
ERROR_ACCESS_DENIED = 5
ERROR_SHARING_VIOLATION = 32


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

    def _set_disk(self, device: Device, *, offline: bool | None = None) -> None:
        number = int(Path(device.path).name.replace("PhysicalDrive", ""))
        commands = [
            "$ErrorActionPreference='Stop'",
            "$ProgressPreference='SilentlyContinue'",
            f"Set-Disk -Number {number} -IsReadOnly $false",
        ]
        if offline is not None:
            commands.append(
                f"Set-Disk -Number {number} -IsOffline "
                + ("$true" if offline else "$false")
            )
        self._powershell("; ".join(commands))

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

    def prepare_write(self, device: Device) -> None:
        self.require_admin()
        current = self.refresh_device(device.id)
        self._set_disk(current, offline=True)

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
            1 | 2,
            None,
            OPEN_EXISTING,
            FILE_FLAG_SEQUENTIAL_SCAN,
            None,
        )
        if handle == INVALID_HANDLE_VALUE or handle is None:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def inspect_layout(self, device: Device) -> ImageLayout:
        mbr = self._read_raw_at(device.path, 0, 512)
        parsed = parse_mbr(mbr, device.size)
        partitions = []
        for offset, number in enumerate(range(4), start=1):
            entry = mbr[446 + offset * 16 : 462 + offset * 16]
            sectors = int.from_bytes(entry[12:16], "little")
            if not sectors:
                continue
            partitions.append(
                PartitionView(
                    number=number,
                    node=rf"{device.path}\Partition{number}",
                    start_sector=int.from_bytes(entry[8:12], "little"),
                    sectors=sectors,
                    type_id=entry[4],
                    bootable=entry[0] == 0x80,
                )
            )
        return ImageLayout(
            disk_id=f"0x{parsed.disk_id:08x}",
            partitions=tuple(partitions),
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
            offset = target.start_sector * 512
            length = target.sectors * 512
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
        if not self.kernel32.GetFileSizeEx(handle, ctypes.byref(result)):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(result.value)

    def _open(self, path: str) -> int:
        handle = self.kernel32.CreateFileW(
            path,
            GENERIC_READ | GENERIC_WRITE,
            0,
            None,
            OPEN_EXISTING,
            FILE_FLAG_WRITE_THROUGH | FILE_FLAG_SEQUENTIAL_SCAN,
            None,
        )
        if handle == INVALID_HANDLE_VALUE or handle is None:
            error = ctypes.get_last_error()
            if error in (ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION):
                raise SafetyError(
                    "Windows could not lock the disk. Close Explorer and any app using "
                    "the card, make sure the disk is offline, and retry as Administrator."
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
        self.prepare_write(device)
        handle = None
        try:
            handle = self._open(device.path)
            if self._raw_size_handle(handle) != device.size:
                raise SafetyError("Windows raw disk size differs from the inspected target")
            self._seek(handle, 0)
            before_fingerprint = None
            after_fingerprint = None
            with image.open("rb", buffering=0) as source:
                before = os.fstat(source.fileno())
                before_fingerprint = file_fingerprint(before)
                total = before.st_size
                if total == 0 or total % 512:
                    raise SdForgeError("Image size must be a nonzero multiple of 512 bytes")
                log("WRITE_STARTED")
                written_digest = hashlib.sha256()
                written = 0
                progress = Progress("WRITE", total, log)
                while data := source.read(CHUNK):
                    if len(data) % 512:
                        raise SdForgeError("Unaligned source read")
                    buffer = ctypes.create_string_buffer(data, len(data))
                    self._write_buffer(handle, buffer, len(data))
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
            buffer = ctypes.create_string_buffer(CHUNK)
            while remaining:
                size = min(CHUNK, remaining)
                data = self._read_buffer(handle, buffer, size)
                digest.update(data)
                progress.add(len(data))
                remaining -= len(data)
            actual = digest.hexdigest()
            log(f"READBACK_SHA256: {actual}")
            if actual != sha256:
                raise VerificationError("Readback does not match the source image")
        finally:
            if handle not in (None, INVALID_HANDLE_VALUE):
                self.kernel32.CloseHandle(handle)
            try:
                current = self.refresh_device(device.id)
            except SafetyError:
                pass
            else:
                self._set_disk(current, offline=False)
                self._powershell(
                    f"Update-Disk -Number {self._disk_number(current)} "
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
                "command -v python3 sfdisk partprobe udevadm blkid dumpe2fs "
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
                    "Run: wsl -u root -- apt update && apt install -y "
                    "python3 util-linux e2fsprogs systemd"
                ),
            }
        return {
            "ready": True,
            "detail": "WSL2 raw-disk mounting and e2fsprogs are available.",
        }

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
        try:
            self._set_disk(current, offline=True)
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
            converted = subprocess.run(
                ["wsl.exe", "-u", "root", "--exec", "wslpath", "-a", str(script)],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
            )
            if converted.returncode:
                raise PlatformError("Could not translate the WSL helper path")
            linux_script = converted.stdout.strip().splitlines()[-1]
            result = subprocess.run(
                [
                    "wsl.exe",
                    "-u",
                    "root",
                    "--exec",
                    "python3",
                    linux_script,
                    "--size-bytes",
                    str(current.size),
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
            )
            log(result.stdout.rstrip())
            if result.returncode:
                raise PlatformError("WSL ext4 expansion failed")
            markers = [
                line.removeprefix("WSL_EXPANSION_RESULT: ")
                for line in result.stdout.splitlines()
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
                self._set_disk(current_after, offline=False)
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
        try:
            self._set_disk(current, offline=True)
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
            result = subprocess.run(
                [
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
                    "--expected-digest",
                    expected_digest,
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
            )
            log(result.stdout.rstrip())
            if result.returncode:
                raise PlatformError("WSL directory copy failed")
            markers = [
                line.removeprefix("WSL_COPY_RESULT: ")
                for line in result.stdout.splitlines()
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
                self._set_disk(current_after, offline=False)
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

