"""Copy filesystem trees into a mounted root filesystem and verify them."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import tempfile
from typing import Callable
import uuid

from .errors import SafetyError, VerificationError
from .image import CHUNK, file_fingerprint


@dataclass(frozen=True)
class TreeEntry:
    path: str
    kind: str
    mode: int
    size: int
    sha256: str | None = None
    link_target: str | None = None

    def comparison_key(self) -> tuple:
        return (self.kind, self.mode, self.size, self.sha256, self.link_target)

    def to_dict(self) -> dict:
        return asdict(self)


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
            (
                self.root_mode,
                [
                    (
                        entry.path,
                        entry.kind,
                        entry.mode,
                        entry.size,
                        entry.sha256,
                        entry.link_target,
                    )
                    for entry in self.entries
                ],
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    @property
    def portable_digest(self) -> str:
        """OS-independent content digest (ignores platform-synthesized POSIX modes and symlink st_size)."""
        payload = json.dumps(
            [
                (
                    entry.path,
                    entry.kind,
                    0 if entry.kind == "symlink" else entry.size,
                    entry.sha256,
                    entry.link_target,
                )
                for entry in self.entries
            ],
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


def _hash_regular(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    with path.open("rb", buffering=0) as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise SafetyError(f"Expected a regular file: {path}")
        while data := handle.read(CHUNK):
            digest.update(data)
        after = os.fstat(handle.fileno())
    if file_fingerprint(before) != file_fingerprint(after):
        raise VerificationError(f"File changed while it was being hashed: {path}")
    return before.st_size, digest.hexdigest()


def scan_tree(
    root: Path,
    progress: Callable[[str], None] | None = None,
) -> TreeManifest:
    try:
        root = root.resolve(strict=True)
    except OSError as error:
        raise SafetyError(f"Cannot read copy source: {root}") from error
    if not root.is_dir():
        raise SafetyError(f"Tree root is not a directory: {root}")
    entries: list[TreeEntry] = []
    total_bytes = 0
    file_count = 0
    directory_count = 0
    symlink_count = 0
    stack: list[tuple[Path, PurePosixPath]] = [(root, PurePosixPath())]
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
                entries.append(
                    TreeEntry(str(relative), "directory", mode=mode, size=0)
                )
                directory_count += 1
                stack.append((child_path, relative))
            elif stat.S_ISREG(info.st_mode):
                size, digest = _hash_regular(child_path)
                entries.append(
                    TreeEntry(
                        str(relative),
                        "file",
                        mode=mode,
                        size=size,
                        sha256=digest,
                    )
                )
                file_count += 1
                total_bytes += size
            elif stat.S_ISLNK(info.st_mode):
                target = os.readlink(child_path)
                entries.append(
                    TreeEntry(
                        str(relative),
                        "symlink",
                        mode=mode,
                        size=info.st_size,
                        link_target=target,
                    )
                )
                symlink_count += 1
            else:
                raise SafetyError(
                    "Unsupported special file in copy source: " + str(relative)
                )
            if progress and (len(entries) == 1 or len(entries) % 1000 == 0):
                progress(f"SCAN: {len(entries)} entries, {total_bytes} bytes")
    entries.sort(key=lambda entry: entry.path)
    manifest = TreeManifest(
        entries=tuple(entries),
        root_mode=stat.S_IMODE(root.stat().st_mode),
        total_bytes=total_bytes,
        file_count=file_count,
        directory_count=directory_count,
        symlink_count=symlink_count,
    )
    if progress:
        progress(
            f"SCAN_COMPLETE: {manifest.file_count} files, "
            f"{manifest.total_bytes} bytes, sha256={manifest.digest}"
        )
    return manifest


def validate_destination_string(destination: str) -> PurePosixPath:
    """Validate a target path before the destination filesystem is mounted."""
    if not destination or "\\" in destination:
        raise SafetyError("Copy destination must be an absolute POSIX path")
    logical = PurePosixPath(destination)
    if not logical.is_absolute() or logical == PurePosixPath("/"):
        raise SafetyError("Copy destination must be a non-root absolute POSIX path")
    if str(logical) != destination:
        raise SafetyError("Copy destination must use a canonical absolute POSIX path")
    if any(part in {"", ".", ".."} for part in logical.parts[1:]):
        raise SafetyError("Copy destination cannot contain empty, dot, or parent parts")
    return logical


def validate_destination(container_root: Path, destination: str) -> Path:
    logical = validate_destination_string(destination)
    root = container_root.resolve(strict=True)
    target = root.joinpath(*logical.parts[1:])
    current = root
    for part in logical.parts[1:-1]:
        current = current / part
        if current.is_symlink():
            raise SafetyError("Copy destination must not traverse symbolic links")
    try:
        parent = target.parent.resolve(strict=True)
    except FileNotFoundError as error:
        raise SafetyError(
            f"Copy destination parent does not exist: {target.parent}"
        ) from error
    try:
        parent.relative_to(root)
    except ValueError as error:
        raise SafetyError("Copy destination escapes the mounted root filesystem") from error
    if parent != target.parent:
        raise SafetyError("Copy destination must not traverse symbolic links")
    if target.exists() or target.is_symlink():
        info = target.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise SafetyError(f"Copy destination exists and is not a directory: {target}")
    return target


def compare_trees(expected: TreeManifest, actual: TreeManifest) -> None:
    if expected.root_mode != actual.root_mode:
        raise VerificationError(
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
        raise VerificationError(
            "Copied tree paths differ: "
            f"missing={missing[:10]}, extra={extra[:10]}"
        )
    for path in sorted(expected_entries):
        if expected_entries[path] != actual_entries[path]:
            raise VerificationError(f"Copied tree entry differs: {path}")


def verify_tree(root: Path, expected: TreeManifest) -> dict:
    actual = scan_tree(root)
    compare_trees(expected, actual)
    return actual.to_dict()


class TreeInstall:
    def __init__(
        self,
        target: Path,
        manifest: TreeManifest,
        backup: Path | None,
        destination: str,
    ) -> None:
        self.target = target
        self.manifest = manifest
        self.backup = backup
        self.destination = destination

    def verify(self) -> dict:
        return verify_tree(self.target, self.manifest)

    def finalize(self) -> None:
        if self.backup and self.backup.exists():
            shutil.rmtree(self.backup)
        self.backup = None
        if hasattr(os, "sync"):
            os.sync()

    def rollback(self) -> None:
        if self.target.exists() and self.target.is_dir():
            shutil.rmtree(self.target)
        if self.backup and self.backup.exists():
            os.rename(self.backup, self.target)
        self.backup = None

    def report(self) -> dict:
        result = self.manifest.to_dict()
        result["destination"] = self.destination
        return result


def install_tree(
    container_root: Path,
    source: Path,
    destination: str,
    log: Callable[[str], None],
    expected_manifest: TreeManifest | None = None,
    *,
    expected_digest: str | None = None,
    verify_after_swap: bool = True,
) -> TreeInstall:
    try:
        source = source.expanduser().resolve(strict=True)
    except OSError as error:
        raise SafetyError(f"Cannot read copy source: {source}") from error
    if not source.is_dir():
        raise SafetyError(f"Copy source is not a directory: {source}")
    target = validate_destination(container_root, destination)
    manifest = scan_tree(source, log)
    if expected_digest is not None and manifest.digest != expected_digest:
        raise VerificationError(
            "Copy source changed after preflight: "
            f"expected tree SHA-256 {expected_digest}, got {manifest.digest}"
        )
    if expected_manifest is not None:
        if manifest.digest != expected_manifest.digest:
            raise VerificationError("Copy source changed after preflight")
        compare_trees(expected_manifest, manifest)
    usage = shutil.disk_usage(target.parent)
    reserve = max(64 * 1024**2, min(1024**3, manifest.total_bytes // 20))
    if usage.free < manifest.total_bytes + reserve:
        raise SafetyError(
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
    backup: Path | None = None
    installation: TreeInstall | None = None
    try:
        log(f"COPY_STARTED: {source} -> {destination}")
        shutil.copytree(
            source,
            stage,
            dirs_exist_ok=True,
            symlinks=True,
            copy_function=shutil.copy2,
        )
        shutil.copystat(source, stage, follow_symlinks=False)
        verify_tree(stage, manifest)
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
        installation = TreeInstall(target, manifest, backup, destination)
        if verify_after_swap:
            installation.verify()
    except BaseException:
        if installation is not None:
            installation.rollback()
        elif backup and backup.exists() and not target.exists():
            os.rename(backup, target)
        if stage.exists():
            shutil.rmtree(stage)
        raise
    log(
        "COPY_WRITTEN: "
        f"{manifest.file_count} files, {manifest.total_bytes} bytes"
    )
    return installation
