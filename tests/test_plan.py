import os
from pathlib import Path

import pytest

from sdcard_forge.core import destination_is_source, make_plan, select_device
from sdcard_forge.errors import SafetyError
from sdcard_forge.model import Device


class FakeBackend:
    def __init__(self, devices, ready=True):
        self.devices = devices
        self.ready = ready

    def list_devices(self):
        return self.devices

    def preflight_expand(self):
        return {"ready": self.ready, "detail": "fake preflight"}


def device(**overrides):
    values = dict(
        id="CID123",
        path="/dev/mmcblk9",
        size=64 * 1024**3,
        platform="linux",
        bus="sd",
        serial="serial",
        removable=True,
        system_disk=False,
        mountpoints=(),
        partitions=("/dev/mmcblk9p1", "/dev/mmcblk9p2"),
    )
    values.update(overrides)
    return Device(**values)


def test_refuses_system_disk():
    target = device(system_disk=True)
    with pytest.raises(SafetyError, match="boot/system"):
        select_device(FakeBackend([target]), target.id)


def test_refuses_non_removable_bus():
    target = device(bus="nvme")
    with pytest.raises(SafetyError, match="non-SD/non-USB"):
        select_device(FakeBackend([target]), target.id)


def test_refuses_ambiguous_selector():
    a = device(id="one", path="/dev/mmcblk9")
    b = device(id="two", path="/dev/mmcblk9")
    with pytest.raises(SafetyError, match="ambiguous"):
        select_device(FakeBackend([a, b]), "/dev/mmcblk9")


def test_auto_selects_sole_removable_sd_or_usb_disk():
    sys_nvme = device(id="sys", path="/dev/nvme0n1", bus="nvme", system_disk=True)
    data_sata = device(id="sata", path="/dev/sda", bus="sata", system_disk=False)
    sd_card = device(id="card-1", path="/dev/mmcblk0", bus="sd", system_disk=False)

    selected = select_device(FakeBackend([sys_nvme, data_sata, sd_card]), "auto")
    assert selected.id == "card-1"


def test_auto_rejects_when_no_or_multiple_candidates():
    sys_nvme = device(id="sys", path="/dev/nvme0n1", bus="nvme", system_disk=True)
    with pytest.raises(SafetyError, match="No removable SD/USB device found"):
        select_device(FakeBackend([sys_nvme]), "auto")

    card_a = device(id="card-a", path="/dev/mmcblk0", bus="sd", system_disk=False)
    card_b = device(id="card-b", path="/dev/sdb", bus="usb", system_disk=False)
    with pytest.raises(SafetyError, match="Multiple SD/USB devices found"):
        select_device(FakeBackend([sys_nvme, card_a, card_b]), "auto")


def test_plan_for_verified_layout(reference_image):
    target = device(size=31299993600)
    plan = make_plan(FakeBackend([target]), target, reference_image)
    assert plan["expansion"]["keep_start_sector"] == 133120
    assert plan["expansion"]["new_sectors"] == 60999680
    assert plan["expansion"]["new_end_sector"] == 61132799
    assert plan["expansion"]["unallocated_tail_bytes_after"] == 0


def test_plan_rejects_unavailable_expansion(reference_image):
    target = device()
    with pytest.raises(SafetyError, match="preflight failed"):
        make_plan(FakeBackend([target], ready=False), target, reference_image)


def test_plan_rejects_card_too_small_for_rootfs(reference_image):
    target = device(size=133120 * 512)
    with pytest.raises(SafetyError, match="larger than the selected card"):
        make_plan(FakeBackend([target]), target, reference_image)


def test_plan_includes_directory_copy(tmp_path, reference_image):
    source = tmp_path / "bishe"
    source.mkdir()
    (source / "readckpt.riscv").write_bytes(b"binary")
    (source / "extract_rate").mkdir()
    (source / "extract_rate" / "input").write_bytes(b"input")
    target = device(size=31299993600)

    plan = make_plan(
        FakeBackend([target]),
        target,
        reference_image,
        copy_source=source,
        copy_destination="/root/bishe",
    )

    assert plan["copy"]["source"] == str(source.resolve())
    assert plan["copy"]["destination"] == "/root/bishe"
    assert plan["copy"]["file_count"] == 2
    assert plan["copy"]["directory_count"] == 1
    assert len(plan["copy"]["digest"]) == 64
    assert any("Copy 2 files" in item for item in plan["operations"])


@pytest.mark.parametrize("destination", ["bishe", "/", "/root/../bishe"])
def test_plan_rejects_unsafe_copy_destination(
    tmp_path, reference_image, destination
):
    target = device(size=31299993600)
    source = tmp_path / "bishe"
    source.mkdir()
    with pytest.raises(SafetyError, match="destination"):
        make_plan(
            FakeBackend([target]),
            target,
            reference_image,
            copy_source=source,
            copy_destination=destination,
        )


def test_windows_source_on_target_drive():
    target = device(
        platform="windows",
        path=r"\\.\PhysicalDrive3",
        bus="usb",
        mountpoints=("E:",),
    )
    image = Path("E:/images/example.img")
    assert destination_is_source(image, target)


@pytest.mark.skipif(os.name == "nt", reason="Linux block device major/minor test requires POSIX")
def test_linux_source_on_different_scsi_disk_with_same_major_is_not_rejected(
    monkeypatch, tmp_path
):
    import os
    from sdcard_forge import linux

    image = tmp_path / "example.img"
    image.write_bytes(b"img")
    target = device(
        platform="linux",
        path="/dev/sdb",
        bus="usb",
        mountpoints=(),
        partitions=("/dev/sdb1", "/dev/sdb2"),
    )

    orig_stat = Path.stat

    def fake_stat(self, *args, **kwargs):
        if self == image:
            st = orig_stat(self, *args, **kwargs)
            return type(
                "Stat",
                (),
                {"st_dev": os.makedev(8, 2), "st_rdev": 0, "st_mode": st.st_mode},
            )()
        if str(self) == "/dev/sdb":
            return type("Stat", (), {"st_dev": 0, "st_rdev": os.makedev(8, 16)})()
        if str(self) == "/dev/sdb1":
            return type("Stat", (), {"st_dev": 0, "st_rdev": os.makedev(8, 17)})()
        if str(self) == "/dev/sdb2":
            return type("Stat", (), {"st_dev": 0, "st_rdev": os.makedev(8, 18)})()
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(linux, "linux_backing_disks", lambda maj, min_: {"sda", "sda2"})

    assert not destination_is_source(image, target)


@pytest.mark.skipif(os.name == "nt", reason="Linux block device major/minor test requires POSIX")
def test_linux_source_on_target_disk_partition_is_rejected(monkeypatch, tmp_path):
    import os
    from sdcard_forge import linux

    image = tmp_path / "example.img"
    image.write_bytes(b"img")
    target = device(
        platform="linux",
        path="/dev/sdb",
        bus="usb",
        mountpoints=(),
        partitions=("/dev/sdb1", "/dev/sdb2"),
    )

    orig_stat = Path.stat

    def fake_stat(self, *args, **kwargs):
        if self == image:
            st = orig_stat(self, *args, **kwargs)
            return type(
                "Stat",
                (),
                {"st_dev": os.makedev(8, 17), "st_rdev": 0, "st_mode": st.st_mode},
            )()
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(linux, "linux_backing_disks", lambda maj, min_: {"sdb", "sdb1"})

    assert destination_is_source(image, target)


def test_plan_verifies_expected_sha256(reference_image):
    from sdcard_forge.errors import VerificationError
    from sdcard_forge.image import hash_file

    target = device(size=31299993600)
    expected, _ = hash_file(reference_image)
    plan = make_plan(
        FakeBackend([target]),
        target,
        reference_image,
        expected_sha256=expected,
    )
    assert plan["image"]["sha256"] == expected

    with pytest.raises(VerificationError, match="SHA-256 mismatch"):
        make_plan(
            FakeBackend([target]),
            target,
            reference_image,
            expected_sha256="0" * 64,
        )

