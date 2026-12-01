#!/usr/bin/python3
"""Expand an already verified image's second partition from inside WSL."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys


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


def find_disk(size_bytes):
    matches = []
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
        if size == size_bytes:
            matches.append(Path("/dev") / name)
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected one newly mounted {size_bytes}-byte disk, found {matches}"
        )
    return matches[0]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--size-bytes", type=int, required=True)
    parser.add_argument("--root-partition", type=int, default=2)
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError("The WSL expansion helper must run as root")
    disk = find_disk(args.size_bytes)
    run(["partprobe", disk])
    run(["udevadm", "settle", "--timeout=20"])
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
    run(["partprobe", disk])
    run(["udevadm", "settle", "--timeout=20"])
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
        if handle.read(446) != header[:446]:
            raise RuntimeError("Boot code or disk signature changed")
    print(
        "WSL_EXPANSION_RESULT: "
        + json.dumps(
            {
                "device": str(disk),
                "card_bytes": args.size_bytes,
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

