#!/usr/bin/python3
"""Install and verify a directory tree in partition 2 from inside WSL."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid


CHUNK = 4 * 1024 * 1024


def run(args: list[object], allowed: tuple[int, ...] = (0,)) -> str:
    command = [str(item) for item in args]
    result = subprocess.run(
        command,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=dict(os.environ, LC_ALL="C"),
    )
    if result.returncode not in allowed:
        raise RuntimeError(
            f"Command failed with {result.returncode}: {' '.join(command)}\n"
            + result.stdout.rstrip()
        )
    if result.stdout:
        print(result.stdout.rstrip(), flush=True)
    return result.stdout


def find_disk(size_bytes: int) -> Path:
    matches = []
    for path in sorted(Path("/sys/class/block").glob("*")):
        if re.fullmatch(r"(sd[a-z]+|mmcblk\d+|vd[a-z]+|xvd[a-z]+)", path.name) is None:
            continue
        if (path / "partition").exists():
            continue
        try:
            size = int((path / "size").read_text()) * 512
        except OSError:
            continue
        if size == size_bytes:
            matches.append(Path("/dev") / path.name)
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected one newly mounted {size_bytes}-byte disk, found {matches}"
        )
    return matches[0]


def device_node(item: dict) -> Path:
    node = Path(item["node"])
    if node.exists():
        return node
    fallback = Path("/dev") / item["node"].rsplit("/", 1)[-1]
    if not fallback.exists():
        raise RuntimeError(f"Partition node is missing: {item['node']}")
    return fallback


def fs_header(partition: Path) -> dict[str, str]:
    values = {}
    for line in run(["dumpe2fs", "-h", partition]).splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            values[key.strip()] = value.strip()
    return values


def hash_node(partition: Path) -> str:
    digest = hashlib.sha256()
    with partition.open("rb", buffering=0) as handle:
        while data := handle.read(CHUNK):
            digest.update(data)
    return digest.hexdigest()


@dataclass(frozen=True)
class TreeEntry:
    path: str
    kind: str
    mode: int
    size: int
    sha256: str | None = None
    link_target: str | None = None

    def digest_value(self) -> tuple:
        return (self.path, self.kind, self.mode, self.size, self.sha256, self.link_target)

    def comparison_key(self) -> tuple:
        return (self.kind, self.mode, self.size, self.sha256, self.link_target)


@dataclass(frozen=True)
class TreeManifest:
    entries: tuple[TreeEntry, ...]
    root_mode: int
    total_bytes: int
    file_count: int
    directory_count: int
    symlink_count: int

    @property
    def digest(self) -> str:
        payload = json.dumps(
            (self.root_mode, [entry.digest_value() for entry in self.entries]),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def to_dict(self) -> dict:
        return {
            "digest": self.digest,
            "root_mode": self.root_mode,
            "total_bytes": self.total_bytes,
            "file_count": self.file_count,
            "directory_count": self.directory_count,
            "symlink_count": self.symlink_count,
        }


def file_fingerprint(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def hash_regular(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    with path.open("rb", buffering=0) as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise RuntimeError(f"Expected a regular file: {path}")
        while data := handle.read(CHUNK):
            digest.update(data)
        after = os.fstat(handle.fileno())
    if file_fingerprint(before) != file_fingerprint(after):
        raise RuntimeError(f"File changed while it was being hashed: {path}")
    return before.st_size, digest.hexdigest()


def scan_tree(root: Path) -> TreeManifest:
    try:
        root = root.resolve(strict=True)
    except OSError as error:
        raise RuntimeError(f"Cannot read copy source: {root}") from error
    if not root.is_dir():
        raise RuntimeError(f"Copy source is not a directory: {root}")
    root_mode = stat.S_IMODE(root.stat().st_mode)
    entries = []
    total_bytes = file_count = directory_count = symlink_count = 0
    stack = [(root, PurePosixPath())]
    while stack:
        current, relative_base = stack.pop()
        with os.scandir(current) as children:
            ordered = sorted(children, key=lambda item: item.name)
        for child in ordered:
            child_path = Path(child.path)
            relative = relative_base / child.name
            info = child.stat(follow_symlinks=False)
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISDIR(info.st_mode):
                entries.append(TreeEntry(str(relative), "directory", mode, 0))
                directory_count += 1
                stack.append((child_path, relative))
            elif stat.S_ISREG(info.st_mode):
                size, digest = hash_regular(child_path)
                entries.append(
                    TreeEntry(str(relative), "file", mode, size, sha256=digest)
                )
                file_count += 1
                total_bytes += size
            elif stat.S_ISLNK(info.st_mode):
                entries.append(
                    TreeEntry(
                        str(relative),
                        "symlink",
                        mode,
                        info.st_size,
                        link_target=os.readlink(child_path),
                    )
                )
                symlink_count += 1
            else:
                raise RuntimeError(f"Unsupported special file in copy source: {relative}")
            if len(entries) == 1 or len(entries) % 1000 == 0:
                print(
                    f"SCAN: {len(entries)} entries, {total_bytes} bytes",
                    flush=True,
                )
    entries.sort(key=lambda entry: entry.path)
    manifest = TreeManifest(
        tuple(entries),
        root_mode,
        total_bytes,
        file_count,
        directory_count,
        symlink_count,
    )
    print(
        f"SCAN_COMPLETE: {file_count} files, {total_bytes} bytes, "
        f"sha256={manifest.digest}",
        flush=True,
    )
    return manifest


def compare_trees(expected: TreeManifest, actual: TreeManifest) -> None:
    if expected.root_mode != actual.root_mode:
        raise RuntimeError(
            f"Copied tree root mode differs: expected {expected.root_mode:o}, "
            f"got {actual.root_mode:o}"
        )
    expected_entries = {entry.path: entry.comparison_key() for entry in expected.entries}
    actual_entries = {entry.path: entry.comparison_key() for entry in actual.entries}
    expected_paths = set(expected_entries)
    actual_paths = set(actual_entries)
    if expected_paths != actual_paths:
        missing = sorted(expected_paths - actual_paths)
        extra = sorted(actual_paths - expected_paths)
        raise RuntimeError(
            f"Copied tree paths differ: missing={missing[:10]}, extra={extra[:10]}"
        )
    for path in sorted(expected_entries):
        if expected_entries[path] != actual_entries[path]:
            raise RuntimeError(f"Copied tree entry differs: {path}")


def destination_path(root: Path, destination: str) -> Path:
    logical = PurePosixPath(destination)
    if (
        not destination
        or "\\" in destination
        or not logical.is_absolute()
        or logical == PurePosixPath("/")
        or str(logical) != destination
        or any(part in {"", ".", ".."} for part in logical.parts[1:])
    ):
        raise RuntimeError("Invalid absolute copy destination")
    root = root.resolve(strict=True)
    target = root.joinpath(*logical.parts[1:])
    current = root
    for part in logical.parts[1:-1]:
        current = current / part
        if current.is_symlink():
            raise RuntimeError("Copy destination must not traverse symbolic links")
    parent = target.parent.resolve(strict=True)
    parent.relative_to(root)
    if parent != target.parent:
        raise RuntimeError("Copy destination must not traverse symbolic links")
    if target.exists() or target.is_symlink():
        if not stat.S_ISDIR(target.lstat().st_mode):
            raise RuntimeError("Copy destination exists and is not a directory")
    return target


@dataclass
class Installation:
    target: Path
    manifest: TreeManifest
    backup: Path | None

    def verify(self) -> None:
        compare_trees(self.manifest, scan_tree(self.target))

    def finalize(self) -> None:
        if self.backup and self.backup.exists():
            shutil.rmtree(self.backup)
        self.backup = None

    def rollback(self) -> None:
        if self.target.exists() and self.target.is_dir():
            shutil.rmtree(self.target)
        if self.backup and self.backup.exists():
            os.rename(self.backup, self.target)
        self.backup = None


def install_tree(
    container_root: Path,
    source: Path,
    destination: str,
    expected_digest: str,
) -> tuple[Installation, dict]:
    try:
        source = source.resolve(strict=True)
    except OSError as error:
        raise RuntimeError(f"Cannot read copy source: {source}") from error
    manifest = scan_tree(source)
    if manifest.digest != expected_digest:
        raise RuntimeError(
            "Copy source changed after preflight: "
            f"expected {expected_digest}, got {manifest.digest}"
        )
    target = destination_path(container_root, destination)
    usage = shutil.disk_usage(target.parent)
    reserve = max(64 * 1024**2, min(1024**3, manifest.total_bytes // 20))
    if usage.free < manifest.total_bytes + reserve:
        raise RuntimeError(
            "Target filesystem has insufficient free space: "
            f"need {manifest.total_bytes + reserve} bytes including reserve, "
            f"available {usage.free} bytes"
        )
    stage = Path(
        tempfile.mkdtemp(
            prefix=f".{target.name}.sdforge-stage-",
            dir=target.parent,
        )
    )
    backup = None
    installation = None
    try:
        print(f"COPY_STARTED: {source} -> {destination}", flush=True)
        shutil.copytree(
            source,
            stage,
            dirs_exist_ok=True,
            symlinks=True,
            copy_function=shutil.copy2,
        )
        shutil.copystat(source, stage, follow_symlinks=False)
        compare_trees(manifest, scan_tree(stage))
        if target.exists():
            backup = target.parent / f".{target.name}.sdforge-backup-{uuid.uuid4().hex}"
            os.rename(target, backup)
        try:
            os.rename(stage, target)
        except BaseException:
            if backup and backup.exists():
                os.rename(backup, target)
                backup = None
            raise
        installation = Installation(target, manifest, backup)
        installation.verify()
    except BaseException:
        if installation is not None:
            installation.rollback()
        elif backup and backup.exists() and not target.exists():
            os.rename(backup, target)
        if stage.exists():
            shutil.rmtree(stage)
        raise
    print(
        f"COPY_WRITTEN: {manifest.file_count} files, {manifest.total_bytes} bytes",
        flush=True,
    )
    return installation, manifest.to_dict()


def mount_rootfs(partition: Path, mountpoint: Path, mode: str) -> None:
    run(
        [
            "mount",
            "-t",
            "ext4",
            "-o",
            f"{mode},nodev,nosuid",
            "--",
            partition,
            mountpoint,
        ]
    )


def result_marker(payload: dict) -> str:
    return "WSL_COPY_RESULT: " + json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    )


def main() -> None:
    argument_parser = argparse.ArgumentParser()
    argument_parser.add_argument("--size-bytes", type=int, required=True)
    argument_parser.add_argument("--source", required=True)
    argument_parser.add_argument("--destination", required=True)
    argument_parser.add_argument("--expected-digest", required=True)
    args = argument_parser.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError("The WSL copy helper must run as root")

    source = Path(args.source)
    if not source.is_dir():
        raise RuntimeError(f"Copy source is not a directory: {source}")

    disk = find_disk(args.size_bytes)
    run(["partprobe", disk])
    run(["udevadm", "settle", "--timeout=20"])
    table = json.loads(run(["sfdisk", "--json", disk]))["partitiontable"]
    parts = table.get("partitions") or []
    if len(parts) != 2:
        raise RuntimeError("This version copies into partition 2 of a two-partition image")
    boot, rootfs = parts
    if int(boot["type"], 16) != 0x0E or not boot.get("bootable"):
        raise RuntimeError("Partition 1 is not the bootable FAT partition")
    if int(rootfs["type"], 16) != 0x83:
        raise RuntimeError("Partition 2 is not a Linux rootfs partition")
    root_node = device_node(rootfs)
    boot_node = device_node(boot)
    if run(["blkid", "-p", "-s", "TYPE", "-o", "value", root_node]).strip() != "ext4":
        raise RuntimeError("Partition 2 is not ext4")

    with disk.open("rb", buffering=0) as handle:
        mbr = handle.read(512)
    if len(mbr) != 512 or mbr[510:512] != b"\x55\xaa":
        raise RuntimeError("Could not read a valid MBR")
    boot_hash = hash_node(boot_node)
    before_fs = fs_header(root_node)

    mountpoint = Path(tempfile.mkdtemp(prefix="sdforge-copy-"))
    mounted = False
    installation = None
    committed = False
    try:
        mount_rootfs(root_node, mountpoint, "rw")
        mounted = True
        installation, result = install_tree(
            mountpoint,
            source,
            args.destination,
            args.expected_digest,
        )
        os.sync()
        run(["umount", "--", mountpoint])
        mounted = False
        run(["e2fsck", "-f", "-p", root_node], allowed=(0, 1))
        mount_rootfs(root_node, mountpoint, "ro")
        mounted = True
        installation.verify()
        run(["umount", "--", mountpoint])
        mounted = False
        mount_rootfs(root_node, mountpoint, "rw")
        mounted = True
        committed = True
        installation.finalize()
        os.sync()
        run(["umount", "--", mountpoint])
        mounted = False
        run(["e2fsck", "-f", "-p", root_node], allowed=(0, 1))
        after_fs = fs_header(root_node)
        for key in ("Filesystem UUID", "Filesystem volume name", "Block size"):
            if before_fs[key] != after_fs[key]:
                raise RuntimeError(f"Filesystem identity changed: {key}")
        if hash_node(boot_node) != boot_hash:
            raise RuntimeError("BOOT contents changed during copy")
        with disk.open("rb", buffering=0) as handle:
            if handle.read(512) != mbr:
                raise RuntimeError("MBR changed during copy")
        result["source"] = str(source)
        result["destination"] = args.destination
        result["all_sd_filesystems_unmounted"] = True
        print(result_marker(result), flush=True)
    except BaseException:
        if installation is not None and not committed:
            if mounted:
                run(["umount", "--", mountpoint])
                mounted = False
            mount_rootfs(root_node, mountpoint, "rw")
            mounted = True
            installation.rollback()
            os.sync()
        raise
    finally:
        if mounted:
            run(["umount", "--", mountpoint])
        if mountpoint.exists():
            shutil.rmtree(mountpoint)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr, flush=True)
        raise
