#!/usr/bin/python3
"""Expand an already verified image's second partition from inside WSL."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time


def run(args, allowed=(0,)):
    result = subprocess.run(
        [str(item) for item in args],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=dict(os.environ, LC_ALL="C"),
    )
    if result.stdout:
        print("+", " ".join(map(str, args)))
        print(result.stdout.rstrip(), flush=True)
    if result.returncode not in allowed:
        raise RuntimeError(f"Command failed with {result.returncode}: {args}")
    return result.stdout


def _mounted_device_numbers() -> set[str]:
    numbers: set[str] = set()
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return numbers
    for line in lines:
        fields = line.split()
        if len(fields) > 2:
            numbers.add(fields[2])
    return numbers


def _disk_has_mounted_fs(sys_disk: Path, mounted_nums: set[str]) -> bool:
    candidates = [sys_disk]
    for child in sys_disk.glob(f"{sys_disk.name}*"):
        if (child / "partition").is_file():
            candidates.append(child)
    for node in candidates:
        try:
            dev = (node / "dev").read_text().strip()
        except OSError:
            continue
        if dev in mounted_nums:
            return True
    return False


def _read_disk_id(dev_path: Path) -> str | None:
    try:
        with dev_path.open("rb", buffering=0) as handle:
            mbr = handle.read(512)
    except OSError:
        return None
    if len(mbr) != 512 or mbr[510:512] != b"\x55\xaa":
        return None
    disk_id = int.from_bytes(mbr[440:444], "little")
    return f"0x{disk_id:08x}"


def find_disk(size_bytes: int, expected_disk_id: str | None = None) -> Path:
    deadline = time.monotonic() + 10.0
    last_matches: list[Path] = []
    while True:
        mounted_nums = _mounted_device_numbers()
        matches: list[Path] = []
        for path in sorted(Path("/sys/class/block").glob("*")):
            name = path.name
            if re.fullmatch(r"(sd[a-z]+|mmcblk\d+|vd[a-z]+|xvd[a-z]+)", name) is None:
                continue
            if (path / "partition").exists():
                continue
            try:
                size = int((path / "size").read_text()) * 512
            except OSError:
                continue
            if size != size_bytes:
                continue
            if _disk_has_mounted_fs(path, mounted_nums):
                continue
            dev_path = Path("/dev") / name
            if not dev_path.exists():
                continue
            if expected_disk_id is not None:
                actual_id = _read_disk_id(dev_path)
                if actual_id is None or actual_id.lower() != expected_disk_id.lower():
                    continue
            matches.append(dev_path)
        last_matches = matches
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1 or time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    raise RuntimeError(
        f"Expected one newly mounted {size_bytes}-byte disk"
        + (f" with disk_id={expected_disk_id}" if expected_disk_id else "")
        + f", found {last_matches}"
    )


def settle_partitions(disk: Path) -> None:
    run(["partprobe", disk])
    if shutil.which("udevadm") and Path("/run/udev/control").exists():
        subprocess.run(
            ["udevadm", "settle", "--timeout=20"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=dict(os.environ, LC_ALL="C"),
        )
    sys_disk = Path("/sys/class/block") / disk.name
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        parts = [p for p in sys_disk.glob(f"{disk.name}*") if (p / "partition").is_file()]
        if parts and all((Path("/dev") / p.name).exists() for p in parts):
            return
        time.sleep(0.25)
    for part in sys_disk.glob(f"{disk.name}*"):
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--size-bytes", type=int, required=True)
    parser.add_argument("--root-partition", type=int, default=2)
    parser.add_argument("--expected-disk-id")
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError("The WSL expansion helper must run as root")
    disk = find_disk(args.size_bytes, expected_disk_id=args.expected_disk_id)
    settle_partitions(disk)
    table = json.loads(run(["sfdisk", "--json", disk]))["partitiontable"]
    parts = table["partitions"]
    index = args.root_partition - 1
    if index < 0 or index >= len(parts):
        raise RuntimeError("Requested rootfs partition does not exist")
    if len(parts) != 2 or args.root_partition != 2:
        raise RuntimeError("This version expands exactly partition 2 of a two-partition image")
    boot, rootfs = parts
    if int(boot["type"], 16) != 0xE or not boot.get("bootable"):
        raise RuntimeError("Partition 1 is not the bootable FAT partition")
    if int(rootfs["type"], 16) != 0x83:
        raise RuntimeError("Partition 2 is not a Linux partition")
    root_node = Path(rootfs["node"])
    if not root_node.exists():
        root_node = Path("/dev") / rootfs["node"].rsplit("/", 1)[-1]
    if run(["blkid", "-p", "-s", "TYPE", "-o", "value", root_node]).strip() != "ext4":
        raise RuntimeError("Partition 2 is not ext4")
    first = disk.open("rb", buffering=0)
    try:
        header = first.read(1024 * 1024)
    finally:
        first.close()
    if len(header) != 1024 * 1024 or header[510:512] != b"\x55\xaa":
        raise RuntimeError("Could not read a valid MBR")
    boot_node = Path(boot["node"])
    if not boot_node.exists():
        boot_node = Path("/dev") / boot["node"].rsplit("/", 1)[-1]

    def hash_node(path):
        digest = hashlib.sha256()
        with path.open("rb", buffering=0) as handle:
            while data := handle.read(4 * 1024 * 1024):
                digest.update(data)
        return digest.hexdigest()

    boot_hash = hash_node(boot_node)
    before_fs = fs_header(root_node)
    run(["e2fsck", "-f", "-p", root_node], allowed=(0, 1))
    start = int(rootfs["start"])
    sectors = args.size_bytes // 512
    new_sectors = sectors - start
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
            str(disk),
        ],
        text=True,
        input=f"size={new_sectors}\n",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=dict(os.environ, LC_ALL="C"),
    )
    print(result.stdout.rstrip(), flush=True)
    if result.returncode:
        raise RuntimeError("Partition expansion failed")
    with disk.open("rb", buffering=0) as handle:
        current = handle.read(512)
    if (
        current[446:462] != header[446:462]
        or current[478:512] != header[478:512]
        or current[510:512] != b"\x55\xaa"
    ):
        raise RuntimeError("sfdisk changed an unrelated MBR entry")
    if current[:446] != header[:446]:
        with disk.open("rb+", buffering=0) as handle:
            handle.write(header[:446] + current[446:])
            handle.flush()
            os.fsync(handle.fileno())
    settle_partitions(disk)
    if not root_node.exists():
        raise RuntimeError("The expanded rootfs node did not reappear")
    after_table = json.loads(run(["sfdisk", "--json", disk]))["partitiontable"]
    after_part = after_table["partitions"][1]
    if (
        int(after_part["start"]) != start
        or int(after_part["size"]) != new_sectors
        or int(after_part["type"], 16) != 0x83
    ):
        raise RuntimeError("Kernel adopted unexpected partition boundaries")
    if after_table.get("id") != table.get("id"):
        raise RuntimeError("Disk signature changed")
    run(["resize2fs", root_node])
    run(["e2fsck", "-f", "-p", root_node], allowed=(0, 1))
    after_fs = fs_header(root_node)
    for key in ("Filesystem UUID", "Filesystem volume name", "Block size"):
        if before_fs[key] != after_fs[key]:
            raise RuntimeError(f"Filesystem identity changed: {key}")
    if set(before_fs["Filesystem features"].split()) - {"needs_recovery"} != set(
        after_fs["Filesystem features"].split()
    ) - {"needs_recovery"}:
        raise RuntimeError("Filesystem feature set changed")
    if after_fs["Filesystem state"] != "clean":
        raise RuntimeError("Expanded ext4 is not clean")
    partition_bytes = new_sectors * 512
    fs_bytes = int(after_fs["Block count"]) * int(after_fs["Block size"])
    if not 0 <= partition_bytes - fs_bytes < int(after_fs["Block size"]):
        raise RuntimeError("ext4 does not fill the expanded partition")
    if hash_node(boot_node) != boot_hash:
        raise RuntimeError("BOOT contents changed")
    with disk.open("rb", buffering=0) as handle:
        post_mbr = handle.read(512)
    if (
        len(post_mbr) != 512
        or post_mbr[:446] != header[:446]
        or post_mbr[446:462] != header[446:462]
        or post_mbr[478:512] != header[478:512]
    ):
        raise RuntimeError("Boot code or unrelated MBR entries changed")
    print("EXPANSION_VERIFIED", flush=True)
    print(
        "WSL_EXPANSION_RESULT: "
        + json.dumps(
            {
                "device": str(disk),
                "card_bytes": args.size_bytes,
                "boot_partition_bytes": int(boot["size"]) * 512,
                "rootfs_partition_bytes": partition_bytes,
                "rootfs_ext4_bytes": fs_bytes,
                "filesystem_uuid": after_fs["Filesystem UUID"],
                "filesystem_state": after_fs["Filesystem state"],
                "disk_id": after_table["id"],
                "unallocated_tail_bytes": args.size_bytes - (start * 512 + partition_bytes),
            }
        ),
        flush=True,
    )


def fs_header(path):
    output = run(["dumpe2fs", "-h", path])
    values = {}
    for line in output.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            values[key.strip()] = value.strip()
    return values


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr, flush=True)
        raise
