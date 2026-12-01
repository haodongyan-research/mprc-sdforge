#!/usr/bin/python3
"""Build an expanded and verified SD card image inside WSL2 using a loop device,
then stream its allocated + ext4-metadata extents to Windows for raw disk flashing.

This bypasses Windows' `wsl --mount \\.\\PHYSICALDRIVEn --bare` restriction on
removable SD/USB card readers while preserving every safety and integrity check.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time


CHUNK = 4 * 1024 * 1024
SECTOR = 512
EXTENT_ALIGN = 4096
EXTENT_MERGE_GAP = 64 * 1024
STAGE_ROOT = Path("/var/tmp")
STAGE_PREFIX = "sdforge-stage-"

_METADATA_RE = re.compile(
    r"\b(?:Primary superblock|Backup superblock|Group descriptors|"
    r"Reserved GDT blocks|Block bitmap|Inode bitmap|Inode table) at (\d+)(?:-(\d+))?"
)


def _load_sibling_module(name: str, filename: str):
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load sibling helper: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def run(args: list[object], *, allowed: tuple[int, ...] = (0,), quiet: bool = False) -> str:
    command = [str(item) for item in args]
    result = subprocess.run(
        command,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=dict(os.environ, LC_ALL="C"),
    )
    if not quiet and result.stdout:
        print("+", " ".join(command), flush=True)
        print(result.stdout.rstrip(), flush=True)
    if result.returncode not in allowed:
        raise RuntimeError(
            f"Command failed with {result.returncode}: {' '.join(command)}\n"
            + result.stdout.rstrip()
        )
    return result.stdout


def settle_loop_partitions(loop_dev: Path) -> None:
    run(["partprobe", loop_dev], allowed=(0, 1))
    sys_disk = Path("/sys/class/block") / loop_dev.name
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        parts = [p for p in sys_disk.glob(f"{loop_dev.name}p*") if (p / "partition").is_file()]
        if parts and all((Path("/dev") / p.name).exists() for p in parts):
            return
        time.sleep(0.2)
    for part in sys_disk.glob(f"{loop_dev.name}p*"):
        if not (part / "partition").is_file():
            continue
        node = Path("/dev") / part.name
        if node.exists():
            continue
        try:
            major, minor = (int(x) for x in (part / "dev").read_text().strip().split(":"))
            os.mknod(node, stat.S_IFBLK | 0o660, os.makedev(major, minor))
        except OSError:
            pass


def parse_ext4_metadata_ranges(
    dumpe2fs_output: str,
    part_offset_bytes: int,
    block_size: int,
) -> list[tuple[int, int]]:
    """Extract all ext4 superblock/GDT/bitmap/inode-table byte ranges from `dumpe2fs`."""
    ranges: list[tuple[int, int]] = [(part_offset_bytes, part_offset_bytes + max(4096, block_size))]
    for match in _METADATA_RE.finditer(dumpe2fs_output):
        start_blk = int(match.group(1))
        end_blk = int(match.group(2)) if match.group(2) is not None else start_blk
        if end_blk < start_blk:
            continue
        byte_start = part_offset_bytes + start_blk * block_size
        byte_end = part_offset_bytes + (end_blk + 1) * block_size
        ranges.append((byte_start, byte_end))
    return ranges


def find_data_extents(path: Path, total_size: int) -> list[tuple[int, int]]:
    """Return all non-hole [start, end) byte ranges in a sparse file via SEEK_DATA/SEEK_HOLE."""
    extents: list[tuple[int, int]] = []
    fd = os.open(path, os.O_RDONLY)
    try:
        offset = 0
        while offset < total_size:
            try:
                data_start = os.lseek(fd, offset, os.SEEK_DATA)
            except OSError:
                break
            if data_start >= total_size:
                break
            try:
                hole_start = os.lseek(fd, data_start, os.SEEK_HOLE)
            except OSError:
                hole_start = total_size
            data_end = min(hole_start, total_size)
            if data_end > data_start:
                extents.append((data_start, data_end))
            offset = data_end
    finally:
        os.close(fd)
    return extents


def align_and_merge_extents(
    ranges: list[tuple[int, int]],
    total_size: int,
    *,
    alignment: int = EXTENT_ALIGN,
    merge_gap: int = EXTENT_MERGE_GAP,
) -> list[tuple[int, int]]:
    """Align ranges outward to `alignment`, clamp to [0, total_size], and merge nearby spans."""
    if total_size <= 0 or not ranges:
        return []
    normalized: list[tuple[int, int]] = []
    for start, end in ranges:
        if end <= start:
            continue
        aligned_start = max(0, (start // alignment) * alignment)
        aligned_end = min(total_size, ((end + alignment - 1) // alignment) * alignment)
        if aligned_end % SECTOR != 0:
            aligned_end = min(total_size, ((aligned_end + SECTOR - 1) // SECTOR) * SECTOR)
        if aligned_end > aligned_start:
            normalized.append((aligned_start, aligned_end))
    if not normalized:
        return []
    normalized.sort()
    merged: list[tuple[int, int]] = [normalized[0]]
    for start, end in normalized[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + merge_gap:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _copy_and_hash(source: Path, dest: Path, expected_sha256: str) -> int:
    digest = hashlib.sha256()
    total = 0
    with source.open("rb", buffering=0) as src, dest.open("wb", buffering=0) as dst:
        while chunk := src.read(CHUNK):
            dst.write(chunk)
            digest.update(chunk)
            total += len(chunk)
        dst.flush()
        os.fsync(dst.fileno())
    actual = digest.hexdigest()
    if actual.lower() != expected_sha256.lower():
        raise RuntimeError(
            f"Staged image SHA-256 mismatch: expected {expected_sha256}, got {actual}"
        )
    return total


def _hash_node(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb", buffering=0) as handle:
        while data := handle.read(CHUNK):
            digest.update(data)
    return digest.hexdigest()


def _fs_header(path: Path) -> dict[str, str]:
    output = run(["dumpe2fs", "-h", path], quiet=True)
    values: dict[str, str] = {}
    for line in output.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            values[key.strip()] = value.strip()
    return values


def cmd_prepare(args: argparse.Namespace) -> None:
    if os.geteuid() != 0:
        raise RuntimeError("The WSL staging helper must run as root")
    image_path = Path(args.image)
    if not image_path.is_file():
        raise RuntimeError(f"Source image not found in WSL: {image_path}")
    card_bytes = args.size_bytes
    if card_bytes <= 0 or card_bytes % SECTOR != 0:
        raise RuntimeError(f"Invalid target card size: {card_bytes}")

    STAGE_ROOT.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=STAGE_PREFIX, dir=STAGE_ROOT))
    card_img = stage_dir / "card.img"
    loop_dev: Path | None = None
    mountpoint: Path | None = None
    mounted = False

    try:
        print(f"WSL_STAGE_DIR: {stage_dir}", flush=True)
        print("WSL_STAGE_COPYING_BASE_IMAGE", flush=True)
        image_bytes = _copy_and_hash(image_path, card_img, args.image_sha256)
        if image_bytes > card_bytes:
            raise RuntimeError("Source image is larger than target card")
        with card_img.open("r+b") as handle:
            handle.truncate(card_bytes)

        loop_out = run(["losetup", "--find", "--show", "--partscan", card_img], quiet=True).strip()
        loop_dev = Path(loop_out.splitlines()[-1].strip())
        print(f"WSL_LOOP_ATTACHED: {loop_dev}", flush=True)
        settle_loop_partitions(loop_dev)

        table = json.loads(run(["sfdisk", "--json", loop_dev], quiet=True))["partitiontable"]
        parts = table.get("partitions") or []
        if len(parts) != 2:
            raise RuntimeError(f"Expected 2 partitions, found {len(parts)}")
        boot, rootfs = parts
        if int(boot["type"], 16) != 0x0E or not boot.get("bootable"):
            raise RuntimeError("Partition 1 is not the bootable FAT partition")
        if int(rootfs["type"], 16) != 0x83:
            raise RuntimeError("Partition 2 is not a Linux ext4 partition")

        boot_node = Path(boot["node"])
        root_node = Path(rootfs["node"])
        if not boot_node.exists() or not root_node.exists():
            raise RuntimeError(f"Loop partition nodes missing: {boot_node}, {root_node}")
        if run(["blkid", "-p", "-s", "TYPE", "-o", "value", root_node], quiet=True).strip() != "ext4":
            raise RuntimeError("Partition 2 is not ext4")

        with loop_dev.open("rb", buffering=0) as handle:
            header = handle.read(1024 * 1024)
        if len(header) != 1024 * 1024 or header[510:512] != b"\x55\xaa":
            raise RuntimeError("Could not read a valid MBR from staged image")

        boot_hash = _hash_node(boot_node)
        before_fs = _fs_header(root_node)
        run(["e2fsck", "-f", "-p", root_node], allowed=(0, 1))

        start = int(rootfs["start"])
        sectors = card_bytes // SECTOR
        new_sectors = sectors - start
        sfdisk_res = subprocess.run(
            [
                "sfdisk",
                "--lock=yes",
                "--no-reread",
                "--no-tell-kernel",
                "--wipe=never",
                "--wipe-partitions=never",
                "-N",
                "2",
                str(loop_dev),
            ],
            text=True,
            input=f"size={new_sectors}\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=dict(os.environ, LC_ALL="C"),
        )
        if sfdisk_res.stdout:
            print(sfdisk_res.stdout.rstrip(), flush=True)
        if sfdisk_res.returncode:
            raise RuntimeError("Partition expansion failed inside WSL loop image")

        with loop_dev.open("rb", buffering=0) as handle:
            current_mbr = handle.read(512)
        if (
            current_mbr[446:462] != header[446:462]
            or current_mbr[478:512] != header[478:512]
            or current_mbr[510:512] != b"\x55\xaa"
        ):
            raise RuntimeError("sfdisk changed an unrelated MBR entry")
        if current_mbr[:446] != header[:446]:
            with loop_dev.open("rb+", buffering=0) as handle:
                handle.write(header[:446] + current_mbr[446:])
                handle.flush()
                os.fsync(handle.fileno())

        settle_loop_partitions(loop_dev)
        if not root_node.exists():
            raise RuntimeError("Expanded rootfs loop partition did not reappear")

        after_table = json.loads(run(["sfdisk", "--json", loop_dev], quiet=True))["partitiontable"]
        after_part = after_table["partitions"][1]
        if (
            int(after_part["start"]) != start
            or int(after_part["size"]) != new_sectors
            or int(after_part["type"], 16) != 0x83
        ):
            raise RuntimeError("Loop kernel adopted unexpected partition boundaries")
        if after_table.get("id") != table.get("id"):
            raise RuntimeError("Disk signature changed during expansion")

        run(["resize2fs", root_node])
        run(["e2fsck", "-f", "-p", root_node], allowed=(0, 1))
        after_fs = _fs_header(root_node)
        for key in ("Filesystem UUID", "Filesystem volume name", "Block size"):
            if before_fs[key] != after_fs[key]:
                raise RuntimeError(f"Filesystem identity changed: {key}")
        if set(before_fs["Filesystem features"].split()) - {"needs_recovery"} != set(
            after_fs["Filesystem features"].split()
        ) - {"needs_recovery"}:
            raise RuntimeError("Filesystem feature set changed")
        if after_fs["Filesystem state"] != "clean":
            raise RuntimeError("Expanded ext4 is not clean")

        partition_bytes = new_sectors * SECTOR
        block_size = int(after_fs["Block size"])
        fs_bytes = int(after_fs["Block count"]) * block_size
        if not 0 <= partition_bytes - fs_bytes < block_size:
            raise RuntimeError("ext4 does not fill the expanded partition")
        if _hash_node(boot_node) != boot_hash:
            raise RuntimeError("BOOT contents changed during expansion")
        with loop_dev.open("rb", buffering=0) as handle:
            post_mbr = handle.read(512)
        if (
            len(post_mbr) != 512
            or post_mbr[:446] != header[:446]
            or post_mbr[446:462] != header[446:462]
            or post_mbr[478:512] != header[478:512]
        ):
            raise RuntimeError("Boot code or unrelated MBR entries changed")
        print("EXPANSION_VERIFIED", flush=True)

        copy_result: dict | None = None
        if args.copy_source:
            copy_helper = _load_sibling_module("wsl_copy_helper", "windows_wsl_install_tree.py")
            copy_source = Path(args.copy_source)
            if not copy_source.is_dir():
                raise RuntimeError(f"Copy source is not a directory: {copy_source}")
            mountpoint = Path(tempfile.mkdtemp(prefix="sdforge-loop-mnt-"))
            copy_helper.mount_rootfs(root_node, mountpoint, "rw")
            mounted = True
            installation, copy_result = copy_helper.install_tree(
                mountpoint,
                copy_source,
                args.copy_destination,
                expected_portable_digest=args.expected_portable_digest,
            )
            os.sync()
            run(["umount", "--", mountpoint], quiet=True)
            mounted = False
            run(["e2fsck", "-f", "-p", root_node], allowed=(0, 1))
            copy_helper.mount_rootfs(root_node, mountpoint, "ro")
            mounted = True
            installation.verify()
            run(["umount", "--", mountpoint], quiet=True)
            mounted = False
            copy_helper.mount_rootfs(root_node, mountpoint, "rw")
            mounted = True
            installation.finalize()
            os.sync()
            run(["umount", "--", mountpoint], quiet=True)
            mounted = False
            run(["e2fsck", "-f", "-p", root_node], allowed=(0, 1))
            after_copy_fs = _fs_header(root_node)
            for key in ("Filesystem UUID", "Filesystem volume name", "Block size"):
                if before_fs[key] != after_copy_fs[key]:
                    raise RuntimeError(f"Filesystem identity changed during copy: {key}")
            if after_copy_fs["Filesystem state"] != "clean":
                raise RuntimeError("ext4 is not clean after copy")
            if _hash_node(boot_node) != boot_hash:
                raise RuntimeError("BOOT contents changed during copy")
            with loop_dev.open("rb", buffering=0) as handle:
                if handle.read(512) != post_mbr:
                    raise RuntimeError("MBR changed during copy")
            copy_result["source"] = str(copy_source)
            copy_result["destination"] = args.copy_destination
            copy_result["all_sd_filesystems_unmounted"] = True
            print("COPY_VERIFIED", flush=True)

        # Collect all ext4 metadata block ranges BEFORE detaching the loop device
        # so zeroed metadata blocks (even if hole-punched) are always written to the card.
        full_dump = run(["dumpe2fs", root_node], quiet=True)
        part_offset_bytes = start * SECTOR
        metadata_ranges = parse_ext4_metadata_ranges(full_dump, part_offset_bytes, block_size)

        os.sync()
        run(["losetup", "-d", loop_dev], quiet=True)
        loop_dev = None

        data_ranges = find_data_extents(card_img, card_bytes)
        all_ranges: list[tuple[int, int]] = [(0, part_offset_bytes), *metadata_ranges, *data_ranges]
        extents = align_and_merge_extents(all_ranges, card_bytes)
        if not extents:
            raise RuntimeError("Computed empty extent map for staged image")

        extent_records = []
        total_write_bytes = 0
        with card_img.open("rb", buffering=0) as handle:
            for offset, end in extents:
                length = end - offset
                handle.seek(offset)
                digest = hashlib.sha256()
                rem = length
                while rem:
                    data = handle.read(min(CHUNK, rem))
                    if not data:
                        raise RuntimeError("Unexpected EOF while hashing staged extent")
                    digest.update(data)
                    rem -= len(data)
                extent_records.append(
                    {"offset": offset, "length": length, "sha256": digest.hexdigest()}
                )
                total_write_bytes += length

        manifest = {
            "stage_dir": str(stage_dir),
            "card_img": str(card_img),
            "card_bytes": card_bytes,
            "extent_count": len(extent_records),
            "total_write_bytes": total_write_bytes,
            "extents": extent_records,
        }
        manifest_path = stage_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        report = {
            "stage_dir": str(stage_dir),
            "manifest_path": str(manifest_path),
            "card_bytes": card_bytes,
            "boot_partition_bytes": int(boot["size"]) * SECTOR,
            "rootfs_partition_bytes": partition_bytes,
            "rootfs_ext4_bytes": fs_bytes,
            "filesystem_uuid": after_fs["Filesystem UUID"],
            "filesystem_state": after_fs["Filesystem state"],
            "disk_id": after_table["id"],
            "unallocated_tail_bytes": card_bytes - (part_offset_bytes + partition_bytes),
            "extent_count": len(extent_records),
            "total_write_bytes": total_write_bytes,
            "copy": copy_result,
        }
        print(
            "WSL_STAGE_RESULT: " + json.dumps(report, ensure_ascii=False, separators=(",", ":")),
            flush=True,
        )
    except BaseException:
        if mounted and mountpoint is not None:
            subprocess.run(["umount", "--", str(mountpoint)], check=False)
        if mountpoint is not None and mountpoint.exists():
            try:
                mountpoint.rmdir()
            except OSError:
                pass
        if loop_dev is not None:
            subprocess.run(["losetup", "-d", str(loop_dev)], check=False)
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    finally:
        if mounted and mountpoint is not None:
            subprocess.run(["umount", "--", str(mountpoint)], check=False)
        if mountpoint is not None and mountpoint.exists():
            try:
                mountpoint.rmdir()
            except OSError:
                pass
        if loop_dev is not None:
            subprocess.run(["losetup", "-d", str(loop_dev)], check=False)


def cmd_stream(args: argparse.Namespace) -> None:
    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    card_img = Path(manifest["card_img"])
    out = sys.stdout.buffer
    with card_img.open("rb", buffering=0) as handle:
        for item in manifest["extents"]:
            offset = int(item["offset"])
            length = int(item["length"])
            sha_bytes = bytes.fromhex(item["sha256"])
            out.write(struct.pack("<QQ32s", offset, length, sha_bytes))
            handle.seek(offset)
            rem = length
            while rem:
                data = handle.read(min(CHUNK, rem))
                if not data:
                    raise RuntimeError("Unexpected EOF while streaming staged extent")
                out.write(data)
                rem -= len(data)
    out.write(struct.pack("<QQ32s", 0, 0, b"\x00" * 32))
    out.flush()


def cmd_cleanup(args: argparse.Namespace) -> None:
    stage_dir = Path(args.stage_dir).resolve()
    try:
        stage_dir.relative_to(STAGE_ROOT.resolve())
    except ValueError as error:
        raise RuntimeError(f"Refusing to remove path outside {STAGE_ROOT}: {stage_dir}") from error
    if not stage_dir.name.startswith(STAGE_PREFIX):
        raise RuntimeError(f"Refusing to remove unexpected directory: {stage_dir}")
    shutil.rmtree(stage_dir, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="subcommand", required=True)

    prep = sub.add_parser("prepare")
    prep.add_argument("--image", required=True)
    prep.add_argument("--image-sha256", required=True)
    prep.add_argument("--size-bytes", type=int, required=True)
    prep.add_argument("--copy-source")
    prep.add_argument("--copy-destination", default="/root/bishe")
    prep.add_argument("--expected-portable-digest")
    prep.set_defaults(func=cmd_prepare)

    stream = sub.add_parser("stream")
    stream.add_argument("--manifest", required=True)
    stream.set_defaults(func=cmd_stream)

    clean = sub.add_parser("cleanup")
    clean.add_argument("--stage-dir", required=True)
    clean.set_defaults(func=cmd_cleanup)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr, flush=True)
        raise
