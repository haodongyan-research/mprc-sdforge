import os
from pathlib import Path
import stat

import pytest

from sdcard_forge.errors import SafetyError, VerificationError
from sdcard_forge.tree import (
    compare_trees,
    install_tree,
    scan_tree,
    validate_destination,
)


def _try_symlink(target: str | Path, link_path: Path) -> bool:
    try:
        os.symlink(target, link_path)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            return False
        raise
    return True


def make_source(root: Path) -> Path:
    source = root / "bishe"
    source.mkdir()
    (source / "readckpt.riscv").write_bytes(b"\x7fELF\x00payload")
    (source / "run.sh").write_text("#!/bin/sh\necho ready\n")
    (source / "run.sh").chmod(0o751)
    nested = source / "extract_rate"
    nested.mkdir(mode=0o750)
    (nested / "input.dat").write_bytes(b"data")
    _try_symlink("readckpt.riscv", source / "current")
    return source


def test_install_copies_directory_contents_and_preserves_metadata(tmp_path):
    source = make_source(tmp_path)
    rootfs = tmp_path / "rootfs"
    (rootfs / "root").mkdir(parents=True)
    manifest = scan_tree(source)

    installation = install_tree(
        rootfs,
        source,
        "/root/bishe",
        lambda message: None,
    )

    destination = rootfs / "root" / "bishe"
    assert (destination / "readckpt.riscv").read_bytes() == b"\x7fELF\x00payload"
    assert (destination / "extract_rate" / "input.dat").read_bytes() == b"data"
    assert not (destination / "bishe").exists()
    if os.name != "nt":
        assert stat.S_IMODE((destination / "run.sh").stat().st_mode) == 0o751
    if (source / "current").is_symlink():
        assert os.readlink(destination / "current") == "readckpt.riscv"
    assert installation.report() == {
        **manifest.to_dict(),
        "destination": "/root/bishe",
    }
    installation.verify()
    installation.finalize()


def test_install_replaces_existing_destination(tmp_path):
    source = make_source(tmp_path)
    rootfs = tmp_path / "rootfs"
    destination = rootfs / "root" / "bishe"
    destination.mkdir(parents=True)
    (destination / "stale").write_text("old")

    installation = install_tree(
        rootfs,
        source,
        "/root/bishe",
        lambda message: None,
    )

    assert not (destination / "stale").exists()
    assert (destination / "readckpt.riscv").is_file()
    installation.verify()
    installation.finalize()


def test_rollback_restores_existing_destination(tmp_path):
    source = make_source(tmp_path)
    rootfs = tmp_path / "rootfs"
    destination = rootfs / "root" / "bishe"
    destination.mkdir(parents=True)
    (destination / "stale").write_text("old")

    installation = install_tree(
        rootfs,
        source,
        "/root/bishe",
        lambda message: None,
    )
    installation.rollback()

    assert (destination / "stale").read_text() == "old"
    assert not (destination / "readckpt.riscv").exists()


def test_source_digest_mismatch_fails_before_replacing_destination(tmp_path):
    source = make_source(tmp_path)
    rootfs = tmp_path / "rootfs"
    destination = rootfs / "root" / "bishe"
    destination.mkdir(parents=True)
    (destination / "keep").write_text("safe")

    changed = tmp_path / "changed"
    changed.mkdir()
    (changed / "different").write_text("different")
    with pytest.raises(VerificationError, match="changed after preflight"):
        install_tree(
            rootfs,
            source,
            "/root/bishe",
            lambda message: None,
            expected_manifest=scan_tree(changed),
        )
    assert (destination / "keep").read_text() == "safe"


def test_copy_failure_rolls_back_existing_destination(tmp_path, monkeypatch):
    source = make_source(tmp_path)
    rootfs = tmp_path / "rootfs"
    destination = rootfs / "root" / "bishe"
    destination.mkdir(parents=True)
    (destination / "keep").write_text("safe")

    from sdcard_forge import tree

    original_verify = tree.verify_tree
    calls = 0

    def fail_after_write(root, manifest):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise VerificationError("simulated verification failure")
        return original_verify(root, manifest)

    monkeypatch.setattr(tree, "verify_tree", fail_after_write)
    with pytest.raises(VerificationError, match="simulated verification"):
        install_tree(
            rootfs,
            source,
            "/root/bishe",
            lambda message: None,
        )
    assert (destination / "keep").read_text() == "safe"


@pytest.mark.parametrize(
    "path",
    [
        "relative/path",
        "/",
        "/root/../escape",
        "/root//empty",
        "/root\\windows",
    ],
)
def test_invalid_destinations_are_rejected(tmp_path, path):
    rootfs = tmp_path / "rootfs"
    (rootfs / "root").mkdir(parents=True)
    with pytest.raises(SafetyError, match="destination"):
        validate_destination(rootfs, path)


def test_destination_cannot_traverse_symlink(tmp_path):
    rootfs = tmp_path / "rootfs"
    outside = tmp_path / "outside"
    rootfs.mkdir()
    outside.mkdir()
    if not _try_symlink(outside, rootfs / "root"):
        pytest.skip("Creating symlinks on Windows requires Developer Mode or Administrator")
    with pytest.raises(SafetyError, match="symbolic links"):
        validate_destination(rootfs, "/root/bishe")


def test_manifest_detects_content_mode_size_type_and_path_changes(tmp_path):
    source = make_source(tmp_path)
    expected = scan_tree(source)

    (source / "run.sh").write_text("changed")
    with pytest.raises(VerificationError, match="entry differs"):
        compare_trees(expected, scan_tree(source))
    (source / "run.sh").write_text("#!/bin/sh\necho ready\n")
    if os.name != "nt":
        (source / "run.sh").chmod(0o700)
        with pytest.raises(VerificationError, match="entry differs"):
            compare_trees(expected, scan_tree(source))
        (source / "run.sh").chmod(0o751)
    (source / "extra").write_text("extra")
    with pytest.raises(VerificationError, match="paths differ"):
        compare_trees(expected, scan_tree(source))


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory mode bits require POSIX")
def test_manifest_detects_root_mode_change(tmp_path):
    source = make_source(tmp_path)
    source.chmod(0o755)
    expected = scan_tree(source)
    source.chmod(0o700)
    with pytest.raises(VerificationError, match="root mode"):
        compare_trees(expected, scan_tree(source))


@pytest.mark.skipif(os.name == "nt", reason="POSIX file mode bits require POSIX")
def test_digest_changes_when_file_mode_changes(tmp_path):
    source = make_source(tmp_path)
    before = scan_tree(source).digest
    (source / "run.sh").chmod(0o644)
    after = scan_tree(source).digest
    assert before != after
