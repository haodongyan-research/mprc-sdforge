"""Linux backend: sysfs, lsblk, sfdisk, e2fsprogs and direct block I/O."""
from __future__ import annotations

import fcntl
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
from typing import Callable

from .backend import Backend
from .errors import SafetyError, SdForgeError, VerificationError
from .image import CHUNK, MbrLayout, SECTOR, file_fingerprint, parse_mbr
from .journal import Progress
from .model import Device, ImageLayout, PartitionView
from .tree import install_tree


SYSTEM_MOUNTPOINTS = frozenset({"/", "/boot", "/boot/efi", "/usr", "/var", "/home"})


def _unescape_mount_path(value: str) -> str:
    return re.sub(
        r"\\([0-7]{3})",
        lambda match: chr(int(match.group(1), 8)),
        value,
    )


def linux_backing_disks(
    major: int,
    minor: int,
    *,
    sys_root: Path = Path("/sys"),
) -> set[str]:
    """Resolve a block device major:minor to all underlying sysfs block names (including dm/md slaves)."""
    if major == 0:
        return set()
    sys_block = sys_root / "class/block"
    dev_link = sys_root / "dev/block" / f"{major}:{minor}"
    try:
        resolved = dev_link.resolve()
    except OSError:
        return set()
    visited: set[str] = set()
    disks: set[str] = set()
    queue: list[Path] = [resolved]
    while queue:
        current = queue.pop()
        name = current.name
        if name in visited:
            continue
        visited.add(name)
        ancestor = current
        while ancestor != ancestor.parent:
            if (sys_block / ancestor.name).exists():
                disks.add(ancestor.name)
            ancestor = ancestor.parent
        slaves_dir = sys_block / name / "slaves"
        if slaves_dir.is_dir():
            try:
                for slave in slaves_dir.iterdir():
                    try:
                        queue.append(slave.resolve())
                    except OSError:
                        disks.add(slave.name)
            except OSError:
                pass
    return disks


def _collect_lsblk_mountpoints(node: dict) -> list[str]:
    mounts: list[str] = []
    for mount in node.get("mountpoints") or ():
        if mount:
            mounts.append(mount)
    for child in node.get("children") or ():
        mounts.extend(_collect_lsblk_mountpoints(child))
    return mounts


def _btrfs_pool_devices(
    device_names: set[str],
    *,
    sys_root: Path = Path("/sys"),
) -> set[str]:
    """Expand any device belonging to a multi-device Btrfs pool to all pool member disks."""
    btrfs_root = sys_root / "fs/btrfs"
    if not device_names or not btrfs_root.is_dir():
        return set()
    extra: set[str] = set()
    try:
        pools = list(btrfs_root.iterdir())
    except OSError:
        return set()
    for pool in pools:
        devices_dir = pool / "devices"
        if not devices_dir.is_dir():
            continue
        try:
            members = list(devices_dir.iterdir())
        except OSError:
            continue
        member_names = {member.name for member in members}
        if not (member_names & device_names):
            continue
        for member in members:
            dev_file = member / "dev"
            try:
                major, minor = (int(x) for x in dev_file.read_text().strip().split(":", 1))
            except (OSError, ValueError):
                extra.add(member.name)
                continue
            extra.update(linux_backing_disks(major, minor, sys_root=sys_root))
    return extra


def _system_disks_from_mountinfo(
    mountinfo_text: str,
    *,
    sys_root: Path = Path("/sys"),
) -> set[str]:
    system_major_minor: set[tuple[int, int]] = set()
    btrfs_present = False
    for line in mountinfo_text.splitlines():
        fields = line.split()
        if len(fields) <= 4:
            continue
        mountpoint = _unescape_mount_path(fields[4])
        if mountpoint not in SYSTEM_MOUNTPOINTS:
            continue
        try:
            major, minor = (int(part) for part in fields[2].split(":", 1))
        except ValueError:
            major, minor = 0, 0
        if major != 0:
            system_major_minor.add((major, minor))
        if "-" in fields:
            sep = fields.index("-")
            if sep + 1 < len(fields) and fields[sep + 1] == "btrfs":
                btrfs_present = True
            if sep + 2 < len(fields):
                source = _unescape_mount_path(fields[sep + 2])
                if source.startswith("/dev/"):
                    try:
                        info = os.stat(source)
                    except OSError:
                        info = None
                    if info is not None and stat.S_ISBLK(info.st_mode):
                        system_major_minor.add(
                            (os.major(info.st_rdev), os.minor(info.st_rdev))
                        )
    system_disks: set[str] = set()
    for major, minor in system_major_minor:
        system_disks.update(linux_backing_disks(major, minor, sys_root=sys_root))
    if btrfs_present:
        system_disks.update(_btrfs_pool_devices(system_disks, sys_root=sys_root))
    return system_disks


class LinuxBackend(Backend):
    name = "linux"

    def __init__(self) -> None:
        self.env = dict(os.environ, LC_ALL="C")

    def _run(
        self,
        args: list[str],
        *,
        allowed: tuple[int, ...] = (0,),
        input_text: str | None = None,
    ) -> str:
        result = subprocess.run(
            args,
            text=True,
            input=input_text,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=self.env,
        )
        if result.returncode not in allowed:
            raise SdForgeError(
                f"Command failed with status {result.returncode}: {' '.join(args)}\n"
                f"{result.stdout.rstrip()}"
            )
        return result.stdout

    def require_root(self) -> None:
        if os.geteuid() != 0:
            raise SafetyError(
                "Linux writes require administrator privileges. "
                "Run `sudo sdforge ...` after reviewing `sdforge plan`."
            )

    def _mountpoints(self, device_numbers: set[str]) -> tuple[str, ...]:
        mounts = []
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            fields = line.split()
            if len(fields) > 4 and fields[2] in device_numbers:
                mounts.append(_unescape_mount_path(fields[4]))
        return tuple(sorted(set(mounts)))

    def _is_mounted(self, mountpoint: Path) -> bool:
        target = str(mountpoint)
        try:
            resolved = str(mountpoint.resolve())
        except OSError:
            resolved = target
        try:
            lines = Path("/proc/self/mountinfo").read_text().splitlines()
        except OSError:
            return False
        for line in lines:
            fields = line.split()
            if len(fields) > 4:
                mounted_at = _unescape_mount_path(fields[4])
                if mounted_at == target or mounted_at == resolved:
                    return True
        return False

    def _unmount_all(self, device: Device) -> None:
        syspath = self._sys(device)
        numbers = set()
        for info in [syspath, *self._partition_syspaths(device)]:
            devfile = info / "dev"
            try:
                numbers.add(devfile.read_text().strip())
            except FileNotFoundError:
                pass
        mounted = self._mountpoints(numbers)
        for mountpoint in sorted(mounted, key=len, reverse=True):
            self._run(["umount", "--", mountpoint])

    def list_devices(self) -> list[Device]:
        raw = json.loads(
            self._run(
                [
                    "lsblk",
                    "-J",
                    "-b",
                    "-o",
                    "NAME,PATH,TYPE,SIZE,RO,RM,MOUNTPOINTS,TRAN,MODEL,SERIAL,PKNAME",
                ]
            )
        )
        system_disks = _system_disks_from_mountinfo(
            Path("/proc/self/mountinfo").read_text()
        )
        devices = []
        for item in raw.get("blockdevices", []):
            if item.get("type") != "disk":
                continue
            path = item.get("path") or ""
            name = item.get("name") or ""
            if not path or not name:
                continue
            syspath = Path("/sys/class/block") / name
            if not syspath.exists():
                continue
            type_path = syspath / "device/type"
            cid_path = syspath / "device/cid"
            bus = item.get("tran")
            if type_path.exists() and type_path.read_text().strip() == "SD":
                bus = "sd"
            parts = item.get("children") or []
            mounts = sorted(set(_collect_lsblk_mountpoints(item)))
            system_disk = name in system_disks or any(
                mount in SYSTEM_MOUNTPOINTS for mount in mounts
            )
            identity = cid_path.read_text().strip() if cid_path.exists() else (
                f"{item.get('serial') or ''}:{item.get('size')}:{name}"
            )
            devices.append(
                Device(
                    id=identity,
                    path=path,
                    size=int(item["size"]),
                    platform="linux",
                    bus=bus,
                    model=str(item.get("model") or "").strip() or None,
                    serial=(item.get("serial") or "").strip() or None,
                    cid=cid_path.read_text().strip() if cid_path.exists() else None,
                    removable=bool(item.get("rm")),
                    system_disk=system_disk,
                    mountpoints=tuple(mounts),
                    partitions=tuple(child["path"] for child in parts if child.get("path")),
                )
            )
        return devices

    def refresh_device(self, identity: str) -> Device:
        matches = [dev for dev in self.list_devices() if dev.id == identity]
        if len(matches) != 1:
            raise SafetyError(
                "The selected card is no longer uniquely present. Reconnect it and inspect again."
            )
        device = matches[0]
        if device.system_disk:
            raise SafetyError("Refusing to operate on a disk that contains the running system")
        return device

    def _sys(self, device: Device) -> Path:
        return Path("/sys/class/block") / Path(device.path).name

    def _partition_syspaths(self, device: Device) -> list[Path]:
        syspath = self._sys(device)
        partitions = [
            path
            for path in syspath.glob(f"{syspath.name}*")
            if (path / "partition").is_file()
        ]
        return sorted(
            partitions,
            key=lambda path: int((path / "partition").read_text().strip()),
        )

    def _node_devices(self, device: Device) -> dict[Path, Path]:
        syspath = self._sys(device)
        paths = [syspath, *self._partition_syspaths(device)]
        return {Path("/dev") / path.name: path for path in paths}

    def _ensure_nodes(self, device: Device) -> None:
        syspath = self._sys(device)
        if not syspath.exists():
            raise SafetyError("The selected card disappeared")
        cid_file = syspath / "device/cid"
        if cid_file.exists() and device.cid and cid_file.read_text().strip() != device.cid:
            raise SafetyError("A different card is now in the reader")
        nodes = self._node_devices(device)
        missing = [node for node in nodes if not node.exists()]
        if not missing:
            if not self._same_device(device):
                raise SafetyError("A different card is now in the reader")
            return
        subprocess.run(
            [
                "udevadm",
                "trigger",
                "--subsystem-match=block",
                "--action=add",
                f"--sysname-match={syspath.name}*",
            ],
            check=False,
            env=self.env,
        )
        subprocess.run(["udevadm", "settle", "--timeout=20"], check=False, env=self.env)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not all(p.exists() for p in nodes):
            time.sleep(0.25)
        if all(p.exists() for p in nodes):
            if not self._same_device(device):
                raise SafetyError("A different card is now in the reader")
            return
        if os.geteuid() != 0:
            raise SafetyError(
                "Device nodes are missing and cannot be recreated without administrator rights"
            )
        for node, info in nodes.items():
            if node.exists():
                continue
            try:
                major, minor = (int(x) for x in (info / "dev").read_text().split(":"))
            except FileNotFoundError:
                continue
            os.mknod(node, stat.S_IFBLK | 0o660, os.makedev(major, minor))
        if not all(node.exists() for node in nodes):
            raise SafetyError("The expected block device nodes did not reappear")
        if not self._same_device(device):
            raise SafetyError("A different card is now in the reader")

    def _same_device(self, device: Device) -> bool:
        syspath = self._sys(device)
        cid_file = syspath / "device/cid"
        if cid_file.exists() and device.cid:
            return cid_file.read_text().strip() == device.cid
        try:
            major, minor = (
                int(value) for value in (syspath / "dev").read_text().strip().split(":")
            )
            return os.makedev(major, minor) == Path(device.path).stat().st_rdev
        except (FileNotFoundError, OSError, ValueError):
            return False

    def _assert_target(self, device: Device, nodes: list[Path]) -> None:
        syspath = self._sys(device)
        if not self._same_device(device):
            raise SafetyError("A different card is now in the reader")
        if int((syspath / "size").read_text()) != device.size // SECTOR:
            raise SafetyError("Selected card capacity changed")
        if (syspath / "ro").read_text().strip() != "0":
            raise SafetyError("Selected card is read-only")
        for node in nodes:
            info = node.stat()
            if not stat.S_ISBLK(info.st_mode):
                raise SafetyError(f"Expected a block device: {node}")
            sysdev = Path("/sys/class/block") / node.name / "dev"
            if sysdev.exists():
                major, minor = (int(x) for x in sysdev.read_text().split(":"))
                if info.st_rdev != os.makedev(major, minor):
                    raise SafetyError(f"Device node identity mismatch: {node}")
        target_nodes = {str(node) for node in self._node_devices(device)}
        for line in Path("/proc/swaps").read_text().splitlines()[1:]:
            fields = line.split()
            if not fields:
                continue
            swap_path = fields[0]
            try:
                resolved = str(Path(swap_path).resolve())
            except OSError:
                resolved = swap_path
            if swap_path in target_nodes or resolved in target_nodes:
                raise SafetyError("Selected card is currently used as swap")
        numbers = set()
        for info in [syspath, *self._partition_syspaths(device)]:
            devfile = info / "dev"
            try:
                numbers.add(devfile.read_text().strip())
            except FileNotFoundError:
                pass
        mounted = self._mountpoints(numbers)
        if mounted:
            raise SafetyError(
                "Selected card still has mounted filesystems: " + ", ".join(mounted)
            )

    def prepare_write(self, device: Device) -> None:
        self.require_root()
        self._ensure_nodes(device)
        self._unmount_all(device)
        self._assert_target(device, list(self._node_devices(device)))

    def flash(
        self,
        device: Device,
        image: Path,
        sha256: str,
        log: Callable[[str], None],
    ) -> None:
        self.prepare_write(device)
        with image.open("rb", buffering=0) as source:
            before = os.fstat(source.fileno())
            total = before.st_size
            if total == 0 or total % SECTOR:
                raise SdForgeError("Image size must be a nonzero multiple of 512 bytes")
            fd = os.open(
                device.path,
                os.O_RDWR | os.O_EXCL | os.O_SYNC | os.O_CLOEXEC | os.O_DIRECT,
            )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_DIRECT:
                    raise SafetyError("The kernel did not enable direct device I/O")
                if os.lseek(fd, 0, os.SEEK_END) != device.size:
                    raise SafetyError("Device size changed before writing")
                os.lseek(fd, 0, os.SEEK_SET)
                log("WRITE_STARTED")
                written_digest = hashlib.sha256()
                written_total = 0
                progress = Progress("WRITE", total, log)
                with mmap.mmap(-1, CHUNK) as buffer:
                    while data := source.read(CHUNK):
                        if len(data) % SECTOR:
                            raise SdForgeError("Unaligned source read")
                        buffer[: len(data)] = data
                        view = memoryview(buffer)[: len(data)]
                        try:
                            offset = 0
                            while offset < len(data):
                                count = os.write(fd, view[offset:])
                                if count <= 0 or count % SECTOR:
                                    raise SdForgeError("Incomplete device write")
                                offset += count
                        finally:
                            view.release()
                        written_digest.update(data)
                        written_total += len(data)
                        progress.add(len(data))
                os.fsync(fd)
                if written_total != total or written_digest.hexdigest() != sha256:
                    raise VerificationError(
                        "The source image changed or was shortened while writing"
                    )
                if file_fingerprint(before) != file_fingerprint(
                    os.fstat(source.fileno())
                ):
                    raise VerificationError(
                        "The source image metadata changed while writing"
                    )
                log("WRITE_FLUSHED")
                log("VERIFY_STARTED")
                os.lseek(fd, 0, os.SEEK_SET)
                digest = hashlib.sha256()
                progress = Progress("VERIFY", total, log)
                with mmap.mmap(-1, CHUNK) as buffer:
                    done = 0
                    while done < total:
                        view = memoryview(buffer)[: min(CHUNK, total - done)]
                        try:
                            count = os.readv(fd, [view])
                            if count <= 0 or count % SECTOR:
                                raise SdForgeError("Incomplete device readback")
                            digest.update(view[:count])
                        finally:
                            view.release()
                        done += count
                        progress.add(count)
                actual = digest.hexdigest()
                log(f"READBACK_SHA256: {actual}")
                if actual != sha256:
                    raise VerificationError(
                        "Readback does not match the source image"
                    )
            finally:
                os.close(fd)
        self._run(["blockdev", "--flushbufs", device.path])
        self._run(["partprobe", device.path])
        self._run(["udevadm", "settle", "--timeout=20"])
        self._ensure_nodes(device)
        self._unmount_all(device)

    def _partition_nodes(self, device: Device) -> list[Path]:
        return [
            Path("/dev") / path.name for path in self._partition_syspaths(device)
        ]

    def _table(self, device: Device) -> dict:
        data = json.loads(self._run(["sfdisk", "--json", device.path]))
        table = data["partitiontable"]
        if table.get("label") != "dos" or table.get("sectorsize") != 512:
            raise SafetyError("Only MBR images with 512-byte sectors are supported")
        return table

    def inspect_layout(self, device: Device) -> ImageLayout:
        self._ensure_nodes(device)
        table = self._table(device)
        partitions = []
        for number, item in enumerate(table["partitions"], start=1):
            partitions.append(
                PartitionView(
                    number=number,
                    node=item["node"],
                    start_sector=int(item["start"]),
                    sectors=int(item["size"]),
                    type_id=int(item["type"], 16),
                    bootable=bool(item.get("bootable")),
                )
            )
        with Path(device.path).open("rb", buffering=0) as handle:
            mbr = handle.read(SECTOR)
        layout = parse_mbr(mbr, device.size)
        return ImageLayout(
            disk_id=f"0x{layout.disk_id:08x}",
            partitions=tuple(partitions),
        )

    def open_read(self, device: Device, partition: int | None = None):
        self._ensure_nodes(device)
        if os.geteuid() == 0:
            self._unmount_all(device)
        if partition is None:
            path = Path(device.path)
        else:
            if partition < 1:
                raise SafetyError("Partition numbers start at 1")
            partitions = self._partition_nodes(device)
            if partition > len(partitions):
                raise SafetyError(f"Partition {partition} does not exist")
            path = partitions[partition - 1]
        self._assert_target(device, list(self._node_devices(device)))
        return path.open("rb", buffering=0)

    def _fs_header(self, partition: Path) -> dict:
        output = self._run(["dumpe2fs", "-h", str(partition)])
        values = {}
        for line in output.splitlines():
            if ":" in line:
                key, value = line.split(":", 1)
                values[key.strip()] = value.strip()
        return values

    def _hash_partition(self, partition: Path) -> str:
        digest = hashlib.sha256()
        with partition.open("rb", buffering=0) as handle:
            while data := handle.read(CHUNK):
                digest.update(data)
        return digest.hexdigest()

    def expand(self, device: Device, image_sha256: str, log: Callable[[str], None]) -> dict:
        self.require_root()
        self._ensure_nodes(device)
        self.prepare_write(device)
        table = self._table(device)
        parts = table["partitions"]
        if len(parts) != 2:
            raise SafetyError(
                f"Automatic expansion requires exactly two partitions; found {len(parts)}"
            )
        boot, rootfs = parts
        if int(boot["type"], 16) != 0xE or not boot.get("bootable"):
            raise SafetyError("Partition 1 is not the bootable FAT boot partition")
        if int(rootfs["type"], 16) != 0x83:
            raise SafetyError("Partition 2 is not a Linux rootfs partition")
        partition_nodes = self._partition_nodes(device)
        if len(partition_nodes) != 2:
            raise SafetyError("Kernel has not discovered both expected partitions")
        root_node = partition_nodes[1]
        root_type = self._run(
            ["blkid", "-p", "-s", "TYPE", "-o", "value", str(root_node)]
        ).strip()
        if root_type != "ext4":
            raise SafetyError("Partition 2 is not ext4; refusing an unsupported conversion")
        root_start = int(rootfs["start"])
        root_sectors = int(rootfs["size"])
        card_sectors = device.size // SECTOR
        boot_node = Path("/dev") / Path(boot["node"]).name
        old_boot_hash = self._hash_partition(boot_node)
        before_fs = self._fs_header(root_node)
        with Path(device.path).open("rb", buffering=0) as handle:
            first_mib = handle.read(1024 * 1024)
        if len(first_mib) != 1024 * 1024:
            raise SafetyError("Could not read the boot area")
        parse_mbr(first_mib[:SECTOR], device.size)
        self._run(["e2fsck", "-f", "-p", str(root_node)], allowed=(0, 1))
        self.prepare_write(device)
        new_sectors = card_sectors - root_start
        log(f"EXPAND_PARTITION: start={root_start}, sectors={new_sectors}")
        result = subprocess.run(
            [
                "sfdisk",
                "--lock=yes",
                "--no-reread",
                "--no-tell-kernel",
                "--wipe=never",
                "--wipe-partitions=never",
                "-N",
                "2",
                device.path,
            ],
            text=True,
            input=f"size={new_sectors}\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=self.env,
        )
        if result.returncode:
            raise SdForgeError(
                f"sfdisk failed with {result.returncode}:\n{result.stdout.rstrip()}"
            )
        self._restore_mbr(first_mib, device, log)
        self._run(["partprobe", device.path])
        self._run(["udevadm", "settle", "--timeout=20"])
        self._ensure_nodes(device)
        after_table = self._table(device)
        after = after_table["partitions"][1]
        if (
            int(after["start"]) != root_start
            or int(after["size"]) != new_sectors
            or int(after["type"], 16) != 0x83
        ):
            raise VerificationError("Kernel adopted unexpected expanded boundaries")
        if after_table.get("id") != table.get("id"):
            raise VerificationError("Disk signature changed during expansion")
        self.prepare_write(device)
        log("EXPAND_FILESYSTEM")
        self._run(["resize2fs", str(root_node)])
        self.prepare_write(device)
        self._run(["e2fsck", "-f", "-p", str(root_node)], allowed=(0, 1))
        after_fs = self._fs_header(root_node)
        for key in ("Filesystem UUID", "Filesystem volume name", "Block size"):
            if before_fs[key] != after_fs[key]:
                raise VerificationError(f"Filesystem identity changed: {key}")
        if set(before_fs["Filesystem features"].split()) - {"needs_recovery"} != set(
            after_fs["Filesystem features"].split()
        ) - {"needs_recovery"}:
            raise VerificationError("Filesystem feature set changed")
        if after_fs["Filesystem state"] != "clean":
            raise VerificationError("Expanded filesystem is not clean")
        fs_bytes = int(after_fs["Block count"]) * int(after_fs["Block size"])
        partition_bytes = new_sectors * SECTOR
        if not 0 <= partition_bytes - fs_bytes < int(after_fs["Block size"]):
            raise VerificationError("ext4 does not fill the expanded partition")
        if self._hash_partition(boot_node) != old_boot_hash:
            raise VerificationError("BOOT partition contents changed")
        with Path(device.path).open("rb", buffering=0) as handle:
            current = handle.read(SECTOR)
        if len(current) != SECTOR or current[:446] != first_mib[:446]:
            raise VerificationError("MBR prefix changed during expansion")
        if (
            current[446:462] != first_mib[446:462]
            or current[478:512] != first_mib[478:512]
        ):
            raise VerificationError(
                "Unrelated MBR partition entries changed during expansion"
            )
        self.prepare_write(device)
        with Path(device.path).open("rb+", buffering=0) as handle:
            os.fsync(handle.fileno())
        report = {
            "device": device.path,
            "device_id": device.id,
            "image_sha256": image_sha256,
            "card_bytes": device.size,
            "boot_partition_bytes": int(boot["size"]) * SECTOR,
            "rootfs_partition_bytes": partition_bytes,
            "rootfs_ext4_bytes": fs_bytes,
            "filesystem_uuid": after_fs["Filesystem UUID"],
            "filesystem_state": after_fs["Filesystem state"],
            "disk_id": after_table["id"],
            "unallocated_tail_bytes": device.size - (root_start * SECTOR + partition_bytes),
            "all_sd_filesystems_unmounted": True,
        }
        if report["unallocated_tail_bytes"] != 0:
            raise VerificationError("Card has unallocated space after expansion")
        log("EXPANSION_VERIFIED")
        return report

    def _restore_mbr(self, image_header: bytes, device: Device, log: Callable[[str], None]) -> None:
        self._ensure_nodes(device)
        with Path(device.path).open("rb", buffering=0) as current:
            updated = current.read(SECTOR)
        if len(updated) != SECTOR or updated[510:512] != b"\x55\xaa":
            raise VerificationError("sfdisk produced an invalid MBR")
        if updated[446:462] != image_header[446:462] or updated[478:512] != image_header[478:512]:
            raise VerificationError("An unrelated partition entry changed")
        if updated[:446] == image_header[:446]:
            return
        restored = image_header[:446] + updated[446:]
        with Path(device.path).open("rb+", buffering=0) as handle:
            handle.write(restored)
            os.fsync(handle.fileno())
            handle.seek(0)
            if handle.read(446) != image_header[:446]:
                raise VerificationError("Boot code and disk signature restoration failed")
        log("MBR_BOOT_RESTORED")

    def preflight_expand(self) -> dict:
        commands = (
            "lsblk",
            "sfdisk",
            "partprobe",
            "udevadm",
            "blkid",
            "blockdev",
            "dumpe2fs",
            "e2fsck",
            "resize2fs",
            "mount",
            "umount",
        )
        missing = [command for command in commands if shutil.which(command) is None]
        if missing:
            return {
                "ready": False,
                "detail": "Missing Linux tools: " + ", ".join(missing),
            }
        return {"ready": True, "detail": "Linux block tools and e2fsprogs are installed."}

    def install_tree(
        self,
        device: Device,
        source: Path,
        destination: str,
        log: Callable[[str], None],
        expected_digest: str,
    ) -> dict:
        self.require_root()
        self.prepare_write(device)
        table = self._table(device)
        parts = table.get("partitions") or []
        if len(parts) != 2 or int(parts[1]["type"], 16) != 0x83:
            raise SafetyError("Copying requires an ext4 rootfs in partition 2")
        partition_nodes = self._partition_nodes(device)
        if len(partition_nodes) != 2:
            raise SafetyError("Kernel has not discovered both expected partitions")
        root_node = partition_nodes[1]
        root_type = self._run(
            ["blkid", "-p", "-s", "TYPE", "-o", "value", str(root_node)]
        ).strip()
        if root_type != "ext4":
            raise SafetyError("Partition 2 is not ext4; refusing to mount it")
        self.prepare_write(device)
        mountpoint = Path(
            tempfile.mkdtemp(prefix="sdforge-copy-", dir="/run")
            if Path("/run").is_dir()
            else tempfile.mkdtemp(prefix="sdforge-copy-")
        )
        mounted = False
        installation = None
        committed = False
        try:
            self._run(
                [
                    "mount",
                    "-t",
                    "ext4",
                    "-o",
                    "rw,nodev,nosuid",
                    "--",
                    str(root_node),
                    str(mountpoint),
                ]
            )
            mounted = True
            installation = install_tree(
                mountpoint,
                source,
                destination,
                log,
                expected_digest=expected_digest,
                verify_after_swap=False,
            )
            os.sync()
            self._run(["umount", "--", str(mountpoint)])
            mounted = False
            self._run(["e2fsck", "-f", "-p", str(root_node)], allowed=(0, 1))
            self._run(
                [
                    "mount",
                    "-t",
                    "ext4",
                    "-o",
                    "ro,nodev,nosuid",
                    "--",
                    str(root_node),
                    str(mountpoint),
                ]
            )
            mounted = True
            report = installation.verify()
            report["destination"] = destination
            self._run(["umount", "--", str(mountpoint)])
            mounted = False
            self._run(
                [
                    "mount",
                    "-t",
                    "ext4",
                    "-o",
                    "rw,nodev,nosuid",
                    "--",
                    str(root_node),
                    str(mountpoint),
                ]
            )
            mounted = True
            committed = True
            installation.finalize()
            os.sync()
            self._run(["umount", "--", str(mountpoint)])
            mounted = False
            self._run(["e2fsck", "-f", "-p", str(root_node)], allowed=(0, 1))
            report["source"] = str(source.expanduser().resolve())
            report["all_sd_filesystems_unmounted"] = True
            return report
        except BaseException:
            if installation is not None and not committed:
                if mounted or self._is_mounted(mountpoint):
                    self._run(["umount", "--", str(mountpoint)])
                    mounted = False
                self._run(
                    [
                        "mount",
                        "-t",
                        "ext4",
                        "-o",
                        "rw,nodev,nosuid",
                        "--",
                        str(root_node),
                        str(mountpoint),
                    ]
                )
                mounted = True
                try:
                    installation.rollback()
                finally:
                    os.sync()
            raise
        finally:
            if mounted or self._is_mounted(mountpoint):
                self._run(["umount", "--", str(mountpoint)])
            if mountpoint.exists() and not self._is_mounted(mountpoint):
                mountpoint.rmdir()

