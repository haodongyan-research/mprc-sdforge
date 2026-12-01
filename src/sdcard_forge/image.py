"""Image validation and MBR inspection using only the Python standard library."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import os
from pathlib import Path
import stat
import time
from typing import Callable

from .errors import SdForgeError, VerificationError

SECTOR = 512
CHUNK = 4 * 1024 * 1024


@dataclass(frozen=True)
class Partition:
    index: int
    start: int
    sectors: int
    type_id: int
    bootable: bool

    @property
    def end(self) -> int:
        return self.start + self.sectors - 1

    @property
    def bytes_(self) -> int:
        return self.sectors * SECTOR

    def to_dict(self) -> dict:
        result = asdict(self)
        result["type"] = f"0x{self.type_id:02x}"
        result["end_sector"] = self.end
        result["bytes"] = self.bytes_
        return result


@dataclass(frozen=True)
class MbrLayout:
    disk_id: int
    partitions: tuple[Partition, ...]

    def to_dict(self) -> dict:
        return {
            "format": "mbr",
            "disk_id": f"0x{self.disk_id:08x}",
            "partitions": [part.to_dict() for part in self.partitions],
        }


def parse_mbr(header: bytes, image_bytes: int) -> MbrLayout:
    if len(header) != SECTOR:
        raise SdForgeError("The image is smaller than one disk sector")
    if header[510:512] != b"\x55\xaa":
        raise SdForgeError("The image does not have an MBR signature (0x55aa)")
    partitions = []
    for index in range(4):
        entry = header[446 + index * 16 : 462 + index * 16]
        type_id = entry[4]
        start = int.from_bytes(entry[8:12], "little")
        sectors = int.from_bytes(entry[12:16], "little")
        if not sectors:
            continue
        if (start + sectors) * SECTOR > image_bytes:
            raise SdForgeError(
                f"Partition {index + 1} extends beyond the image's declared size"
            )
        partitions.append(
            Partition(index, start, sectors, type_id, entry[0] == 0x80)
        )
    if not partitions:
        raise SdForgeError("The MBR contains no partitions")
    id_offset = 440
    disk_id = int.from_bytes(header[id_offset : id_offset + 4], "little")
    return MbrLayout(disk_id, tuple(partitions))


def file_fingerprint(stat_result: os.stat_result) -> tuple[int, ...]:
    return (
        stat_result.st_dev,
        stat_result.st_ino,
        stat_result.st_size,
        stat_result.st_mtime_ns,
        stat_result.st_ctime_ns,
    )


def hash_file(
    path: Path,
    progress: Callable[[str, int, int, float], None] | None = None,
) -> tuple[str, int]:
    with path.open("rb", buffering=0) as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise SdForgeError(f"Image is not a regular file: {path}")
        digest = hashlib.sha256()
        done = 0
        started = last = time.monotonic()
        while data := handle.read(CHUNK):
            digest.update(data)
            done += len(data)
            now = time.monotonic()
            if progress and (now - last >= 5 or done == before.st_size):
                progress("HASH", done, before.st_size, started)
                last = now
        after = os.fstat(handle.fileno())
        if file_fingerprint(before) != file_fingerprint(after):
            raise SdForgeError("Image changed while it was being hashed")
        if done != before.st_size:
            raise SdForgeError("Image read did not cover the complete declared size")
        return digest.hexdigest(), done


def inspect_image(path: Path) -> dict:
    try:
        handle = path.open("rb", buffering=0)
    except OSError as error:
        raise SdForgeError(f"Cannot read image: {path}") from error
    with handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise SdForgeError(f"Image is not a regular file: {path}")
        if before.st_size < SECTOR:
            raise SdForgeError("The image is empty or smaller than one disk sector")
        header = handle.read(SECTOR)
        after_header = os.fstat(handle.fileno())
        if file_fingerprint(before) != file_fingerprint(after_header):
            raise SdForgeError("Image changed while its partition table was read")
        layout = parse_mbr(header, before.st_size)
        partitions = layout.partitions
        boot = partitions[0]
        rootfs = partitions[-1]
        handle.seek(boot.start * SECTOR)
        fat_header = handle.read(SECTOR)
        handle.seek(rootfs.start * SECTOR + 1024)
        ext4_header = handle.read(1024)
        after_fs = os.fstat(handle.fileno())
    if file_fingerprint(before) != file_fingerprint(after_fs):
        raise SdForgeError("Image changed while its filesystems were inspected")
    bytes_per_sector = (
        int.from_bytes(fat_header[11:13], "little") if len(fat_header) >= 13 else 0
    )
    if len(fat_header) != SECTOR or fat_header[510:512] != b"\x55\xaa":
        raise SdForgeError(
            "The image's first partition does not contain the expected FAT boot sector"
        )
    if bytes_per_sector not in {512, 1024, 2048, 4096}:
        raise SdForgeError(
            "The image's first partition has an invalid FAT sector size"
        )
    if len(ext4_header) != 1024 or ext4_header[56:58] != b"\x53\xef":
        raise SdForgeError(
            "The image's second partition does not contain an ext4 superblock"
        )
    return {
        "path": str(path.resolve()),
        "bytes": before.st_size,
        "sha256": None,
        "layout": layout.to_dict(),
    }


def verify_hash(expected_sha256: str | None, actual_sha256: str) -> None:
    if expected_sha256 is not None and expected_sha256.lower() != actual_sha256.lower():
        raise VerificationError(
            f"Image SHA-256 mismatch: expected {expected_sha256.lower()}, "
            f"got {actual_sha256.lower()}"
        )

