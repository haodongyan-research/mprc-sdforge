import hashlib
import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from sdcard_forge import windows
from sdcard_forge.backend import Backend
from sdcard_forge.core import flash_and_expand
from sdcard_forge.errors import VerificationError
from sdcard_forge.journal import RunJournal
from sdcard_forge.model import Device, ImageLayout, PartitionView


def device(size=31299993600):
    return Device(
        id="test-card",
        path="/dev/mmcblk9",
        size=size,
        platform="linux",
        bus="sd",
        serial="serial",
        removable=True,
        system_disk=False,
    )


class MemoryBackend(Backend):
    name = "memory"

    def __init__(self, image: Path, *, fail_expand=False, fail_copy=False):
        self.image = image
        self.data = bytearray(image.stat().st_size)
        self.fail_expand = fail_expand
        self.fail_copy = fail_copy
        self.flashes = 0
        self.expands = 0
        self.copies = 0
        self.target = device(max(image.stat().st_size, 2 * 1024**3))

    def list_devices(self):
        return [self.target]

    def refresh_device(self, identity):
        return self.target

    def prepare_write(self, target):
        pass

    def flash(self, target, image, sha256, log):
        self.flashes += 1
        self.data[: image.stat().st_size] = image.read_bytes()

    def inspect_layout(self, target):
        from sdcard_forge.image import parse_mbr

        parsed = parse_mbr(bytes(self.data[:512]), len(self.data))
        return ImageLayout(
            f"0x{parsed.disk_id:08x}",
            tuple(
                PartitionView(
                    part.index + 1,
                    f"/dev/mmcblk9p{part.index + 1}",
                    part.start,
                    part.sectors,
                    part.type_id,
                    part.bootable,
                )
                for part in parsed.partitions
            ),
        )

    def open_read(self, target, partition=None):
        if partition is None:
            return io.BytesIO(self.data)
        layout = self.inspect_layout(target)
        part = layout.partitions[partition - 1]
        start = part.start_sector * 512
        end = start + part.sectors * 512
        return io.BytesIO(self.data[start:end])

    def expand(self, target, image_sha256, log):
        self.expands += 1
        if self.fail_expand:
            raise RuntimeError("simulated expansion interruption")
        log("EXPANSION_VERIFIED")
        return {"expanded": True, "unallocated_tail_bytes": 0}

    def install_tree(self, target, source, destination, log, expected_digest):
        self.copies += 1
        if self.fail_copy:
            raise RuntimeError("simulated copy interruption")
        from sdcard_forge.tree import scan_tree

        manifest = scan_tree(source)
        if manifest.digest != expected_digest:
            raise RuntimeError("unexpected source digest")
        log("COPY_VERIFIED")
        return {
            **manifest.to_dict(),
            "source": str(source),
            "destination": destination,
            "all_sd_filesystems_unmounted": True,
        }


def test_core_flash_verifies_then_expands(reference_image, tmp_path):
    backend = MemoryBackend(reference_image)
    journal = RunJournal.create(tmp_path / "runs", "success")

    report = flash_and_expand(
        backend,
        backend.target,
        reference_image,
        expected_sha256=hashlib.sha256(reference_image.read_bytes()).hexdigest(),
        journal=journal,
    )

    assert report["expanded"] is True
    assert backend.flashes == 1
    assert backend.expands == 1
    assert journal.state["status"] == "complete"
    assert journal.state["stage"] == "complete"


def test_expansion_failure_can_resume_without_rewriting(reference_image, tmp_path):
    backend = MemoryBackend(reference_image, fail_expand=True)
    journal = RunJournal.create(tmp_path / "runs", "resume")

    with pytest.raises(RuntimeError, match="simulated expansion"):
        flash_and_expand(
            backend,
            backend.target,
            reference_image,
            expected_sha256=None,
            journal=journal,
        )
    journal.fail(RuntimeError("simulated expansion interruption"))
    assert journal.state["stage"] == "expand"

    backend.fail_expand = False
    from sdcard_forge.core import resume

    resume_journal = RunJournal.open(journal.directory)
    report = resume(backend, journal.directory, resume_journal)

    assert report["expanded"] is True
    assert backend.flashes == 1
    assert backend.expands == 2


def test_copy_runs_after_expansion_and_resume_skips_flash(reference_image, tmp_path):
    source = tmp_path / "bishe"
    source.mkdir()
    (source / "readckpt.riscv").write_bytes(b"binary")
    (source / "extract_rate").mkdir()
    (source / "extract_rate" / "run.sh").write_text("#!/bin/sh\n")
    backend = MemoryBackend(reference_image, fail_copy=True)
    journal = RunJournal.create(tmp_path / "runs", "copy")
    from sdcard_forge.core import make_plan, resume
    from sdcard_forge.tree import scan_tree

    plan = make_plan(
        backend,
        backend.target,
        reference_image,
        copy_source=source,
        copy_destination="/root/bishe",
    )
    with pytest.raises(RuntimeError, match="simulated copy"):
        flash_and_expand(
            backend,
            backend.target,
            reference_image,
            expected_sha256=None,
            journal=journal,
            copy_source=source,
            copy_destination="/root/bishe",
            copy_digest=plan["copy"]["digest"],
        )
    assert journal.state["stage"] == "copy"
    journal.fail(RuntimeError("simulated copy interruption"))

    backend.fail_copy = False
    resumed = resume(backend, journal.directory, RunJournal.open(journal.directory))
    assert resumed["copy"]["destination"] == "/root/bishe"
    assert resumed["copy"]["digest"] == scan_tree(source).digest
    assert backend.flashes == 1
    assert backend.expands == 1
    assert backend.copies == 2
    assert RunJournal.open(journal.directory).state["stage"] == "complete"


def test_windows_raw_reader_offsets_partition(monkeypatch):
    payload = bytes(range(64)) * 8

    class FakeKernel:
        @staticmethod
        def CloseHandle(handle):
            return True

    class FakeBackend:
        kernel32 = FakeKernel()

        @staticmethod
        def _raw_size_handle(handle):
            return len(payload)

        @staticmethod
        def _seek(handle, position):
            handle.position = position

        @staticmethod
        def _read_buffer(handle, buffer, amount):
            start = handle.position
            return payload[start : start + amount]

    handle = SimpleNamespace(position=0)
    reader = windows.WindowsRawReader(FakeBackend(), handle, offset=64, length=128)
    assert reader.read(80) == payload[64:144]
    reader.seek(0)
    assert reader.read() == payload[64:192]
    reader.close()


def test_windows_disk_number():
    target = SimpleNamespace(path=r"\\.\PhysicalDrive7")
    assert windows.WindowsBackend._disk_number(target) == 7


def test_windows_preflight_expand_checks_all_tools_and_sets_wsl_utf8(monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        if args == ["wsl.exe", "--version"]:
            return SimpleNamespace(returncode=0, stdout="WSL version: 2.0\n", stderr="")
        return SimpleNamespace(returncode=1, stdout="MISSING: partprobe e2fsck\n", stderr="")

    monkeypatch.setattr(windows.subprocess, "run", fake_run)
    backend = object.__new__(windows.WindowsBackend)
    result = backend.preflight_expand()

    assert result["ready"] is False
    assert "partprobe e2fsck" in result["detail"]
    assert len(calls) == 2
    for _args, kwargs in calls:
        assert kwargs["env"]["WSL_UTF8"] == "1"
    check_script = calls[1][0][-1]
    assert "for cmd in " in check_script
    for tool in ("python3", "sfdisk", "partprobe", "blkid", "dumpe2fs", "e2fsck", "resize2fs", "mount", "umount"):
        assert tool in check_script


def test_windows_translate_wsl_path_ignores_stderr_warnings(monkeypatch):
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return SimpleNamespace(
            returncode=0,
            stdout="/mnt/d/gitDatabase/mprc-sdforge/README.md\n",
            stderr="wsl: 无法检测嵌套虚拟化支持，错误： ERROR_INVALID_DATA\n",
        )

    monkeypatch.setattr(windows.subprocess, "run", fake_run)
    backend = object.__new__(windows.WindowsBackend)
    translated = backend._translate_wsl_path(Path(r"D:\gitDatabase\mprc-sdforge\README.md"))

    assert translated == "/mnt/d/gitDatabase/mprc-sdforge/README.md"
    assert captured["kwargs"]["stderr"] == windows.subprocess.PIPE
    assert captured["kwargs"]["env"]["WSL_UTF8"] == "1"


def test_windows_clean_disk_text_strips_control_chars_and_spaces():
    assert windows._clean_disk_text("\x01") == ""
    assert windows._clean_disk_text(" SDHC \x00") == "SDHC"
    assert windows._clean_disk_text("0000_1234.") == "0000_1234."


def test_windows_stage_card_metadata_and_extent_merging():
    import importlib.util
    import sys
    import sdcard_forge

    helper_path = (
        Path(sdcard_forge.__file__).parent
        / "scripts"
        / "windows_wsl_stage_card.py"
    )
    spec = importlib.util.spec_from_file_location("windows_wsl_stage_card_test", helper_path)
    helper = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = helper
    spec.loader.exec_module(helper)

    sample_dump = """
Group 0: (Blocks 0-32767)
  Primary superblock at 0, Group descriptors at 1-4
  Reserved GDT blocks at 5-10
  Block bitmap at 11 (+11), Inode bitmap at 12 (+12)
  Inode table at 13-20 (+13)
Group 1: (Blocks 32768-65535)
  Backup superblock at 32768, Group descriptors at 32769-32772
  Block bitmap at 32780, Inode bitmap at 32781
  Inode table at 32782-32790
"""
    part_off = 133120 * 512
    ranges = helper.parse_ext4_metadata_ranges(sample_dump, part_off, 4096)
    assert (part_off + 32768 * 4096, part_off + 32769 * 4096) in ranges
    assert (part_off + 32782 * 4096, part_off + 32791 * 4096) in ranges

    merged = helper.align_and_merge_extents(
        [(0, 512), (4096, 8192), (1024 * 1024, 1024 * 1024 + 512)],
        total_size=4 * 1024 * 1024,
        alignment=4096,
        merge_gap=65536,
    )
    assert merged == [(0, 8192), (1024 * 1024, 1024 * 1024 + 4096)]


def test_windows_write_and_verify_staged_extents(monkeypatch):
    import struct

    disk_size = 1024 * 1024
    fake_disk = bytearray(b"\xaa" * disk_size)
    ext1_data = b"A" * 4096
    ext2_data = b"Z" * 8192
    ext1_off = 0
    ext2_off = 65536

    stream_payload = (
        struct.pack("<QQ32s", ext1_off, len(ext1_data), hashlib.sha256(ext1_data).digest())
        + ext1_data
        + struct.pack("<QQ32s", ext2_off, len(ext2_data), hashlib.sha256(ext2_data).digest())
        + ext2_data
        + struct.pack("<QQ32s", 0, 0, b"\x00" * 32)
    )

    class FakeProc:
        def __init__(self):
            self.stdout = io.BytesIO(stream_payload)
            self.stderr = io.BytesIO(b"")
            self._rc = 0

        def poll(self):
            return self._rc

        def wait(self):
            return self._rc

    class FakeKernel:
        @staticmethod
        def FlushFileBuffers(handle):
            return True

        @staticmethod
        def CloseHandle(handle):
            return True

    target = Device(
        id="windows:|1048576|SDHC",
        path=r"\\.\PhysicalDrive2",
        size=disk_size,
        platform="windows",
        bus="sd",
        system_disk=False,
    )
    backend = object.__new__(windows.WindowsBackend)
    backend.kernel32 = FakeKernel()
    pos = {"value": 0}
    monkeypatch.setattr(backend, "refresh_device", lambda identity: target)
    monkeypatch.setattr(backend, "_lock_and_dismount_volumes", lambda dev: [])
    monkeypatch.setattr(backend, "_release_volume_handles", lambda handles: None)
    monkeypatch.setattr(backend, "_set_disk", lambda *a, **k: False)
    monkeypatch.setattr(backend, "_powershell", lambda script: "")
    monkeypatch.setattr(backend, "_open", lambda path: 999)
    monkeypatch.setattr(backend, "_raw_size_handle", lambda h: disk_size)
    monkeypatch.setattr(backend, "_seek", lambda h, p: pos.__setitem__("value", p))

    def fake_write(h, buf, size):
        start = pos["value"]
        fake_disk[start : start + size] = bytes(buf[:size])
        pos["value"] += size

    def fake_read(h, buf, size):
        start = pos["value"]
        data = bytes(fake_disk[start : start + size])
        pos["value"] += size
        return data

    monkeypatch.setattr(backend, "_write_buffer", fake_write)
    monkeypatch.setattr(backend, "_read_buffer", fake_read)
    monkeypatch.setattr(windows.subprocess, "Popen", lambda *a, **k: FakeProc())

    logs = []
    written = backend._write_and_verify_staged_extents(
        target,
        "/mnt/d/script.py",
        "/var/tmp/sdforge-stage-x/manifest.json",
        len(ext1_data) + len(ext2_data),
        logs.append,
    )
    assert len(written) == 2
    assert bytes(fake_disk[ext1_off : ext1_off + len(ext1_data)]) == ext1_data
    assert bytes(fake_disk[ext2_off : ext2_off + len(ext2_data)]) == ext2_data
    assert any("ALL_EXTENTS_READBACK_VERIFIED" in line for line in logs)


def test_windows_install_tree_uses_wsl_mount_and_helper(monkeypatch, tmp_path):
    from sdcard_forge.tree import scan_tree

    calls = []
    source = tmp_path / "bishe"
    source.mkdir()
    (source / "readckpt.riscv").write_bytes(b"\x7fELFpayload")
    manifest = scan_tree(source)
    target = Device(
        id="windows-card",
        path=r"\\.\PhysicalDrive7",
        size=16 * 1024**3,
        platform="windows",
        bus="usb",
        system_disk=False,
    )

    class FakeCompleted:
        def __init__(self, returncode=0, stdout=""):
            self.returncode = returncode
            self.stdout = stdout

    backend = object.__new__(windows.WindowsBackend)
    monkeypatch.setattr(backend, "require_admin", lambda: None)
    monkeypatch.setattr(
        backend,
        "preflight_expand",
        lambda: {"ready": True, "detail": "ready"},
    )
    monkeypatch.setattr(backend, "refresh_device", lambda identity: target)
    monkeypatch.setattr(backend, "inspect_layout", lambda dev: ImageLayout("0xc3f84a26", ()))
    monkeypatch.setattr(backend, "_set_disk", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        backend,
        "_powershell",
        lambda script: calls.append(["powershell", script]) or "",
    )
    monkeypatch.setattr(
        backend,
        "_translate_wsl_path",
        lambda path: "/mnt/c/" + path.name,
    )

    def fake_run(args, **kwargs):
        calls.append(args)
        return FakeCompleted()

    def fake_streaming(args, log):
        calls.append(args)
        lines = [
            "COPY_VERIFIED",
            'WSL_COPY_RESULT: {"destination":"/root/bishe",'
            '"file_count":1,"digest":"abc"}',
        ]
        for line in lines:
            log(line)
        return 0, lines

    monkeypatch.setattr(windows.subprocess, "run", fake_run)
    monkeypatch.setattr(backend, "_run_wsl_streaming", fake_streaming)
    log_lines = []
    report = backend.install_tree(
        target,
        source,
        "/root/bishe",
        log_lines.append,
        manifest.digest,
    )

    helper = next(
        call
        for call in calls
        if "--exec" in call and "python3" in call
    )
    assert helper[:6] == [
        "wsl.exe",
        "-u",
        "root",
        "--exec",
        "python3",
        "/mnt/c/windows_wsl_install_tree.py",
    ]
    assert helper[6:8] == ["--size-bytes", str(target.size)]
    assert "--source" in helper and "/mnt/c/bishe" in helper
    assert [helper[helper.index("--destination") + 1]] == ["/root/bishe"]
    assert [helper[helper.index("--expected-portable-digest") + 1]] == [
        manifest.portable_digest
    ]
    assert [helper[helper.index("--expected-disk-id") + 1]] == ["0xc3f84a26"]
    assert any(call[:2] == ["wsl.exe", "--mount"] for call in calls)
    assert [call for call in calls if call[:2] == ["wsl.exe", "--unmount"]]
    assert report["destination"] == "/root/bishe"
    assert report["device_id"] == "windows-card"
    assert "COPY_VERIFIED" in "\n".join(log_lines)


def test_windows_inspect_layout_parses_both_mbr_partitions(monkeypatch, reference_image):
    with reference_image.open("rb") as handle:
        mbr = handle.read(512)
    target = Device(
        id="windows-card",
        path=r"\\.\PhysicalDrive7",
        size=16 * 1024**3,
        platform="windows",
        bus="usb",
        system_disk=False,
    )
    backend = object.__new__(windows.WindowsBackend)
    monkeypatch.setattr(backend, "_read_raw_at", lambda path, offset, size: mbr)

    layout = backend.inspect_layout(target)
    assert layout.disk_id == "0xc3f84a26"
    assert len(layout.partitions) == 2
    boot, rootfs = layout.partitions
    assert boot.number == 1
    assert boot.start_sector == 2048
    assert boot.sectors == 131072
    assert boot.type_id == 0x0E
    assert boot.bootable is True
    assert rootfs.number == 2
    assert rootfs.start_sector == 133120
    assert rootfs.sectors == 2938880
    assert rootfs.type_id == 0x83
    assert rootfs.bootable is False


def test_windows_raw_size_handle_uses_ioctl_disk_get_length_info():
    import ctypes

    captured = {}

    class FakeKernel:
        @staticmethod
        def DeviceIoControl(
            handle, code, in_buf, in_size, out_buf, out_size, returned, overlapped
        ):
            captured["code"] = code
            ctypes.memmove(out_buf, ctypes.byref(ctypes.c_longlong(31266439168)), 8)
            return True

        @staticmethod
        def GetFileSizeEx(handle, result):
            raise AssertionError("GetFileSizeEx should not be called when IOCTL succeeds")

    backend = object.__new__(windows.WindowsBackend)
    backend.kernel32 = FakeKernel()
    assert backend._raw_size_handle(123) == 31266439168
    assert captured["code"] == windows.IOCTL_DISK_GET_LENGTH_INFO


def test_windows_aligned_buffer_is_4096_byte_aligned():
    import ctypes

    backing, buf, view = windows._aligned_buffer(4096)
    try:
        assert ctypes.addressof(buf) % 4096 == 0
        view[:4] = b"TEST"
        assert bytes(buf[:4]) == b"TEST"
    finally:
        view.release()
        del buf
        del backing


def test_windows_wsl_copy_helper_matches_package_tree_digest(tmp_path):
    import importlib.util
    import stat
    import sys
    import sdcard_forge
    from sdcard_forge.tree import scan_tree

    source = tmp_path / "bishe"
    source.mkdir()
    (source / "readckpt.riscv").write_bytes(b"\x7fELFbinary")
    (source / "run.sh").write_text("#!/bin/sh\necho ok\n")
    (source / "extract_rate").mkdir()
    (source / "extract_rate" / "input.info").write_bytes(b"input")
    helper_path = (
        Path(sdcard_forge.__file__).parent
        / "scripts"
        / "windows_wsl_install_tree.py"
    )
    spec = importlib.util.spec_from_file_location("windows_wsl_copy_helper", helper_path)
    helper = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = helper
    spec.loader.exec_module(helper)

    pkg_manifest = scan_tree(source)
    wsl_manifest = helper.scan_tree(source)
    assert wsl_manifest.digest == pkg_manifest.digest
    assert wsl_manifest.portable_digest == pkg_manifest.portable_digest

    # Verify normalize_drvfs_modes restores +x on ELF & shebang scripts and 0644 on data files
    if os.name != "nt":
        (source / "readckpt.riscv").chmod(0o644)
        (source / "run.sh").chmod(0o644)
        (source / "extract_rate" / "input.info").chmod(0o777)
        helper.normalize_drvfs_modes(source)
        assert stat.S_IMODE((source / "readckpt.riscv").stat().st_mode) == 0o755
        assert stat.S_IMODE((source / "run.sh").stat().st_mode) == 0o755
        assert stat.S_IMODE((source / "extract_rate" / "input.info").stat().st_mode) == 0o644
        # portable_digest remains identical despite mode normalization
        assert helper.scan_tree(source).portable_digest == pkg_manifest.portable_digest


@pytest.mark.skipif(os.name == "nt", reason="Linux backend requires POSIX/fcntl")
def test_linux_install_tree_mounts_checks_and_unmounts(monkeypatch, tmp_path):
    import shutil
    from sdcard_forge import linux
    from sdcard_forge.tree import scan_tree

    source = tmp_path / "bishe"
    source.mkdir()
    (source / "input").write_bytes(b"input")
    commands = []
    backend = object.__new__(linux.LinuxBackend)

    monkeypatch.setattr(backend, "require_root", lambda: None)
    monkeypatch.setattr(backend, "prepare_write", lambda device: None)
    monkeypatch.setattr(backend, "_is_mounted", lambda path: False)
    monkeypatch.setattr(
        backend,
        "_table",
        lambda device: {
            "partitions": [
                {"type": "0e"},
                {"type": "83"},
            ]
        },
    )
    monkeypatch.setattr(
        backend,
        "_partition_nodes",
        lambda device: [Path("/dev/sdz1"), Path("/dev/sdz2")],
    )
    mountpoint = tmp_path / "mount"
    backing = tmp_path / "rootfs-backing"
    (backing / "root").mkdir(parents=True)

    def fake_mkdtemp(*, prefix, dir=None):
        if prefix == "sdforge-copy-":
            mountpoint.mkdir()
            return str(mountpoint)
        stage = Path(dir) / f"{prefix}test"
        stage.mkdir()
        return str(stage)

    monkeypatch.setattr(linux.tempfile, "mkdtemp", fake_mkdtemp)

    def fake_run(args, **kwargs):
        commands.append(args)
        if args[0] == "blkid":
            return "ext4"
        if args[0] == "mount":
            for child in list(backing.iterdir()):
                shutil.move(str(child), str(mountpoint / child.name))
        elif args[0] == "umount":
            for child in list(mountpoint.iterdir()):
                shutil.move(str(child), str(backing / child.name))
        return ""

    monkeypatch.setattr(backend, "_run", fake_run)
    digest = scan_tree(source).digest
    report = backend.install_tree(
        device(),
        source,
        "/root/bishe",
        lambda message: None,
        digest,
    )

    assert report["digest"] == digest
    assert report["destination"] == "/root/bishe"
    assert any(command[0] == "mount" for command in commands)
    assert sum(1 for command in commands if command[:2] == ["e2fsck", "-f"]) == 2
    assert any(command[:1] == ["umount"] for command in commands)
    assert not mountpoint.exists()
    assert (backing / "root" / "bishe" / "input").read_bytes() == b"input"


@pytest.mark.skipif(os.name == "nt", reason="Linux backend requires POSIX/fcntl")
def test_linux_install_tree_never_rmtree_still_mounted_dir(monkeypatch, tmp_path):
    from sdcard_forge import linux
    from sdcard_forge.tree import scan_tree

    source = tmp_path / "bishe"
    source.mkdir()
    (source / "input").write_bytes(b"input")
    backend = object.__new__(linux.LinuxBackend)

    monkeypatch.setattr(backend, "require_root", lambda: None)
    monkeypatch.setattr(backend, "prepare_write", lambda device: None)
    monkeypatch.setattr(backend, "_is_mounted", lambda path: True)
    monkeypatch.setattr(
        backend,
        "_table",
        lambda device: {"partitions": [{"type": "0e"}, {"type": "83"}]},
    )
    monkeypatch.setattr(
        backend,
        "_partition_nodes",
        lambda device: [Path("/dev/sdz1"), Path("/dev/sdz2")],
    )
    mountpoint = tmp_path / "mount"
    sentinel = mountpoint / "important-rootfs-file"

    def fake_mkdtemp(*, prefix, dir=None):
        mountpoint.mkdir()
        sentinel.write_text("do not delete")
        return str(mountpoint)

    monkeypatch.setattr(linux.tempfile, "mkdtemp", fake_mkdtemp)

    def fake_run(args, **kwargs):
        if args[0] == "blkid":
            return "ext4"
        if args[0] == "mount":
            raise RuntimeError("simulated mount error")
        if args[0] == "umount":
            raise RuntimeError("simulated umount busy")
        return ""

    monkeypatch.setattr(backend, "_run", fake_run)
    with pytest.raises(RuntimeError, match="simulated umount busy"):
        backend.install_tree(
            device(),
            source,
            "/root/bishe",
            lambda message: None,
            scan_tree(source).digest,
        )
    assert sentinel.read_text() == "do not delete"


@pytest.mark.skipif(os.name == "nt", reason="Linux backend requires POSIX/fcntl")
def test_linux_expand_allows_grown_partition2_mbr(monkeypatch, tmp_path, reference_image):
    import struct
    from sdcard_forge import linux

    disk = tmp_path / "fake-disk"
    disk_size = 2 * 1024**3
    with reference_image.open("rb") as src, disk.open("wb") as handle:
        handle.write(src.read(1024 * 1024))
        handle.truncate(disk_size)
    boot_part = tmp_path / "fake-boot"
    boot_part.write_bytes(b"BOOT" * 1024)
    root_part = tmp_path / "fake-root"
    root_part.write_bytes(b"ROOT" * 1024)

    target = Device(
        id="fake-linux-card",
        path=str(disk),
        size=disk_size,
        platform="linux",
        bus="sd",
        removable=True,
        system_disk=False,
    )
    backend = object.__new__(linux.LinuxBackend)
    backend.env = dict(os.environ, LC_ALL="C")

    new_sectors = (disk_size // 512) - 133120
    expanded = {"done": False}

    monkeypatch.setattr(backend, "require_root", lambda: None)
    monkeypatch.setattr(backend, "_ensure_nodes", lambda dev: None)
    monkeypatch.setattr(backend, "prepare_write", lambda dev: None)
    monkeypatch.setattr(backend, "_partition_nodes", lambda dev: [boot_part, root_part])
    monkeypatch.setattr(backend, "_hash_partition", lambda path: "boot-hash")

    def fake_table(dev):
        size = new_sectors if expanded["done"] else 2938880
        return {
            "id": "0xc3f84a26",
            "partitions": [
                {
                    "node": str(boot_part),
                    "start": 2048,
                    "size": 131072,
                    "type": "e",
                    "bootable": True,
                },
                {
                    "node": str(root_part),
                    "start": 133120,
                    "size": size,
                    "type": "83",
                },
            ],
        }

    monkeypatch.setattr(backend, "_table", fake_table)

    def fake_fs_header(path):
        blocks = (new_sectors * 512) // 4096 if expanded["done"] else (2938880 * 512) // 4096
        return {
            "Filesystem UUID": "11111111-2222-3333-4444-555555555555",
            "Filesystem volume name": "rootfs",
            "Block size": "4096",
            "Block count": str(blocks),
            "Filesystem features": "has_journal ext_attr resize_inode",
            "Filesystem state": "clean",
        }

    monkeypatch.setattr(backend, "_fs_header", fake_fs_header)

    def fake_run(args, **kwargs):
        if args[0] == "blkid":
            return "ext4"
        return ""

    monkeypatch.setattr(backend, "_run", fake_run)

    def fake_subprocess_run(args, **kwargs):
        assert args[0] == "sfdisk"
        with disk.open("r+b") as handle:
            mbr = bytearray(handle.read(512))
            struct.pack_into("<I", mbr, 462 + 12, new_sectors)
            handle.seek(0)
            handle.write(mbr)
        expanded["done"] = True
        return SimpleNamespace(returncode=0, stdout="sfdisk ok\n")

    monkeypatch.setattr(linux.subprocess, "run", fake_subprocess_run)

    logs = []
    report = backend.expand(target, "img-sha", logs.append)
    assert report["rootfs_partition_bytes"] == new_sectors * 512
    assert report["unallocated_tail_bytes"] == 0
    assert "EXPANSION_VERIFIED" in logs

    # If resize2fs/something later corrupts MBR boot code (bytes 0..445), expand must fail.
    expanded["done"] = False

    def corrupt_prefix_run(args, **kwargs):
        if args[0] == "blkid":
            return "ext4"
        if args[0] == "resize2fs":
            with disk.open("r+b") as handle:
                handle.seek(0)
                handle.write(b"X" * 16)
        return ""

    monkeypatch.setattr(backend, "_run", corrupt_prefix_run)
    with pytest.raises(VerificationError, match="MBR prefix changed"):
        backend.expand(target, "img-sha", lambda msg: None)


@pytest.mark.skipif(os.name == "nt", reason="Linux backend requires POSIX/fcntl")
def test_linux_btrfs_pool_devices_finds_all_member_disks(tmp_path):
    from sdcard_forge.linux import _btrfs_pool_devices

    sys_root = tmp_path / "sys"
    sda = sys_root / "devices/pci0/ata1/block/sda"
    sda2 = sda / "sda2"
    sdb = sys_root / "devices/pci0/ata2/block/sdb"
    sdb2 = sdb / "sdb2"
    for directory in (sda, sda2, sdb, sdb2):
        directory.mkdir(parents=True)
    (sda2 / "dev").write_text("8:2\n")
    (sdb2 / "dev").write_text("8:18\n")

    class_block = sys_root / "class/block"
    class_block.mkdir(parents=True)
    for name, target in (("sda", sda), ("sda2", sda2), ("sdb", sdb), ("sdb2", sdb2)):
        os.symlink(target, class_block / name)

    dev_block = sys_root / "dev/block"
    dev_block.mkdir(parents=True)
    os.symlink(sda2, dev_block / "8:2")
    os.symlink(sdb2, dev_block / "8:18")

    pool_devices = sys_root / "fs/btrfs/11111111-2222-3333-4444-555555555555/devices"
    pool_devices.mkdir(parents=True)
    os.symlink(sda2, pool_devices / "sda2")
    os.symlink(sdb2, pool_devices / "sdb2")

    members = _btrfs_pool_devices({"sda", "sda2"}, sys_root=sys_root)
    assert {"sda", "sda2", "sdb", "sdb2"} <= members


@pytest.mark.skipif(os.name == "nt", reason="Linux backend requires POSIX/fcntl")
def test_linux_backing_disks_resolves_lvm_luks_slaves(tmp_path):
    from sdcard_forge.linux import linux_backing_disks

    sys_root = tmp_path / "sys"
    sda = sys_root / "devices/pci0/ata1/block/sda"
    sda3 = sda / "sda3"
    dm0 = sys_root / "devices/virtual/block/dm-0"
    dm1 = sys_root / "devices/virtual/block/dm-1"
    for directory in (sda, sda3, dm0, dm1):
        directory.mkdir(parents=True)

    class_block = sys_root / "class/block"
    class_block.mkdir(parents=True)
    os.symlink(sda, class_block / "sda")
    os.symlink(sda3, class_block / "sda3")
    os.symlink(dm0, class_block / "dm-0")
    os.symlink(dm1, class_block / "dm-1")

    (dm1 / "slaves").mkdir()
    os.symlink(dm0, dm1 / "slaves/dm-0")
    (dm0 / "slaves").mkdir()
    os.symlink(sda3, dm0 / "slaves/sda3")

    dev_block = sys_root / "dev/block"
    dev_block.mkdir(parents=True)
    os.symlink(dm1, dev_block / "253:1")

    disks = linux_backing_disks(253, 1, sys_root=sys_root)
    assert {"dm-1", "dm-0", "sda3", "sda"} <= disks


@pytest.mark.skipif(os.name == "nt", reason="Linux backend requires POSIX/fcntl")
def test_linux_open_read_unmounts_automounted_partitions_when_root(monkeypatch, tmp_path):
    from sdcard_forge import linux

    fake_dev = tmp_path / "mmcblk9"
    fake_dev.write_bytes(b"hello")
    target = device()
    target = Device(**{**target.__dict__, "path": str(fake_dev)})
    backend = object.__new__(linux.LinuxBackend)
    events = []

    monkeypatch.setattr(linux.os, "geteuid", lambda: 0)
    monkeypatch.setattr(backend, "_ensure_nodes", lambda dev: events.append("ensure"))
    monkeypatch.setattr(backend, "_unmount_all", lambda dev: events.append("unmount"))
    monkeypatch.setattr(backend, "_node_devices", lambda dev: {fake_dev: tmp_path})
    monkeypatch.setattr(backend, "_assert_target", lambda dev, nodes: events.append("assert"))

    with backend.open_read(target) as handle:
        assert handle.read() == b"hello"
    assert events == ["ensure", "unmount", "assert"]


@pytest.mark.skipif(os.name == "nt", reason="Linux backend requires POSIX/fcntl")
def test_linux_assert_target_swaps_exact_node_match(monkeypatch, tmp_path):
    from sdcard_forge import linux
    from sdcard_forge.errors import SafetyError

    backend = object.__new__(linux.LinuxBackend)
    sys_dir = tmp_path / "sys_sda"
    sys_dir.mkdir()
    (sys_dir / "size").write_text(str(1024))
    (sys_dir / "ro").write_text("0")

    target = Device(
        id="usb-sda",
        path="/dev/sda",
        size=1024 * 512,
        platform="linux",
        bus="usb",
    )
    monkeypatch.setattr(backend, "_sys", lambda dev: sys_dir)
    monkeypatch.setattr(backend, "_same_device", lambda dev: True)
    monkeypatch.setattr(backend, "_partition_syspaths", lambda dev: [])
    monkeypatch.setattr(
        backend,
        "_node_devices",
        lambda dev: {Path("/dev/sda"): sys_dir, Path("/dev/sda1"): sys_dir},
    )
    monkeypatch.setattr(backend, "_mountpoints", lambda nums: ())

    orig_read_text = Path.read_text
    swaps_content = {"text": "Filename\tType\tSize\n/dev/sdaa1 partition 1024\n"}

    def fake_read_text(self, *args, **kwargs):
        if str(self) == "/proc/swaps":
            return swaps_content["text"]
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    # /dev/sdaa1 must NOT trigger a false positive for /dev/sda
    backend._assert_target(target, [])

    # /dev/sda1 MUST be rejected
    swaps_content["text"] = "Filename\tType\tSize\n/dev/sda1 partition 1024\n"
    with pytest.raises(SafetyError, match="swap"):
        backend._assert_target(target, [])
