"""Platform-neutral orchestration for inspect, plan, burn and resume."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re

from .backend import Backend
from .errors import SafetyError, VerificationError
from .image import hash_file, inspect_image, verify_hash, SECTOR
from .journal import RunJournal
from .model import Device
from .tree import scan_tree, validate_destination_string


SUPPORTED_BUSES = frozenset({"sd", "usb", "mmc", "sdbus"})


def candidate_devices(backend: Backend) -> list[Device]:
    return [
        dev
        for dev in backend.list_devices()
        if not dev.system_disk and (dev.bus or "").lower() in SUPPORTED_BUSES
    ]


def select_device(backend: Backend, selector: str) -> Device:
    if selector.lower() == "auto":
        matches = candidate_devices(backend)
        if not matches:
            raise SafetyError(
                "No removable SD/USB device found for --device auto. "
                "Insert a card or run `sdforge list`."
            )
        if len(matches) > 1:
            details = "\n".join(
                f"  - {dev.path} ({dev.size / 1000**3:.2f} GB, "
                f"bus={dev.bus or '-'}, model={dev.model or '-'}, id={dev.id})"
                for dev in matches
            )
            raise SafetyError(
                "Multiple SD/USB devices found; --device auto requires exactly one "
                f"candidate:\n{details}\nSpecify --device with the exact device ID."
            )
        return matches[0]
    devices = backend.list_devices()
    matches = [
        dev
        for dev in devices
        if selector in {dev.id, dev.path, dev.cid, str(dev.path).replace("/dev/", "")}
    ]
    if not matches:
        raise SafetyError(
            f"No device matches {selector!r}. Run `sdforge list` and inspect again."
        )
    if len(matches) > 1:
        raise SafetyError(
            f"Selector {selector!r} is ambiguous. Use the exact device ID."
        )
    device = matches[0]
    if device.system_disk:
        raise SafetyError("Refusing to select the boot/system disk")
    if (device.bus or "").lower() not in SUPPORTED_BUSES:
        raise SafetyError(
            "Refusing a non-SD/non-USB target. "
            f"{device.path} reports bus type {device.bus or 'unknown'}."
        )
    return device


def destination_is_source(image: Path, device: Device) -> bool:
    if device.platform == "windows":
        image_text = str(image)
        match = re.match(r"^([A-Za-z]:)", image_text)
        image_drive = match.group(1).lower() if match else ""
        return any(
            mount.lower().rstrip("\\/") == image_drive
            for mount in device.mountpoints
            if image_drive
        )
    if device.platform == "linux":
        try:
            resolved_source = image.resolve()
        except OSError:
            resolved_source = image
        for mount in device.mountpoints:
            if not mount:
                continue
            try:
                mount_path = Path(mount).resolve()
                if resolved_source == mount_path or resolved_source.is_relative_to(mount_path):
                    return True
            except OSError:
                continue
        try:
            source = image.stat()
        except OSError:
            return False
        target_name = Path(device.path).name
        if (
            os.name == "posix"
            and hasattr(os, "major")
            and hasattr(os, "minor")
            and os.major(source.st_dev) != 0
        ):
            from .linux import linux_backing_disks

            backing = linux_backing_disks(
                os.major(source.st_dev), os.minor(source.st_dev)
            )
            if target_name in backing:
                return True
        for candidate in (device.path, *device.partitions):
            try:
                target_stat = Path(candidate).stat()
            except OSError:
                continue
            target_rdev = getattr(target_stat, "st_rdev", 0)
            if target_rdev and source.st_dev == target_rdev:
                return True
        return False
    return False


def make_plan(
    backend: Backend,
    device: Device,
    image_path: Path,
    *,
    expected_sha256: str | None = None,
    copy_source: Path | None = None,
    copy_destination: str = "/root/bishe",
) -> dict:
    if device.size <= 0 or device.size % SECTOR:
        raise SafetyError("The target disk size is not a nonzero multiple of 512 bytes")
    if destination_is_source(image_path, device):
        raise SafetyError("The source image is stored on the target disk")
    image = inspect_image(image_path)
    if expected_sha256 is not None:
        actual_sha256, actual_bytes = hash_file(image_path)
        verify_hash(expected_sha256, actual_sha256)
        if actual_bytes != image["bytes"]:
            raise VerificationError("Image size changed while hashing")
        image["sha256"] = actual_sha256
    partitions = image["layout"]["partitions"]
    if len(partitions) != 2:
        raise SafetyError(
            "This version expands exactly two-partition MBR images; "
            f"the image has {len(partitions)}"
        )
    boot, rootfs = partitions
    if boot["type"] != "0x0e" or not boot["bootable"]:
        raise SafetyError("Partition 1 is not the expected bootable FAT16 (LBA) partition")
    if rootfs["type"] != "0x83":
        raise SafetyError("Partition 2 is not a Linux rootfs partition")
    if boot["end_sector"] >= rootfs["start"]:
        raise SafetyError("The BOOT and rootfs partitions overlap or are out of order")
    if image["bytes"] > device.size:
        raise SafetyError("Image is larger than the selected card")
    if rootfs["start"] >= device.size // SECTOR:
        raise SafetyError("The rootfs partition lies beyond the target card")
    card_sectors = device.size // SECTOR
    root_start = rootfs["start"]
    new_root_sectors = card_sectors - root_start
    future_end = root_start + new_root_sectors - 1
    preflight = backend.preflight_expand()
    if not preflight["ready"]:
        raise SafetyError(
            "Expansion preflight failed before any destructive operation: "
            + preflight["detail"]
        )
    operations = [
        "Unmount all target filesystems",
        "Write the image to the start of the target card",
        "Read back every image byte and compare SHA-256",
        "Keep BOOT partition and MBR bootstrap bytes unchanged",
        "Grow partition 2 through the final card sector",
        "Grow the ext4 filesystem and run a consistency check",
    ]
    plan = {
        "image": image,
        "device": device.to_dict(),
        "operations": operations,
        "expansion": {
            "partition_number": 2,
            "keep_start_sector": root_start,
            "new_sectors": new_root_sectors,
            "new_end_sector": future_end,
            "new_bytes": new_root_sectors * SECTOR,
            "unallocated_tail_bytes_after": (
                device.size - (root_start + new_root_sectors) * SECTOR
            ),
        },
        "platform_preflight": preflight,
    }
    if copy_source is not None:
        logical_destination = validate_destination_string(str(copy_destination))
        try:
            resolved_source = copy_source.expanduser().resolve(strict=True)
        except OSError as error:
            raise SafetyError(f"Cannot read copy source: {copy_source}") from error
        if destination_is_source(resolved_source, device):
            raise SafetyError("The copy source is stored on the target disk")
        manifest = scan_tree(resolved_source)
        operations.append(
            f"Copy {manifest.file_count} files to {logical_destination.as_posix()}"
        )
        operations.append("Verify every copied file, mode, symlink and tree digest")
        plan["copy"] = {
            "source": str(resolved_source),
            "destination": logical_destination.as_posix(),
            **manifest.to_dict(),
        }
    return plan


def verify_written_card(
    backend: Backend,
    device: Device,
    image_path: Path,
    image_bytes: int,
    expected_sha256: str,
    journal: RunJournal,
) -> None:
    """Compare the post-write MBR, BOOT partition, and first image region."""
    layout = backend.inspect_layout(device)
    source = inspect_image(image_path)
    source_parts = source["layout"]["partitions"]
    if len(layout.partitions) != 2 or len(source_parts) != 2:
        raise VerificationError("Expected two partitions after flashing")
    target_parts = layout.partitions
    if (
        target_parts[0].start_sector != source_parts[0]["start"]
        or target_parts[0].sectors != source_parts[0]["sectors"]
        or target_parts[0].type_id != source_parts[0]["type_id"]
        or target_parts[0].bootable != source_parts[0]["bootable"]
        or target_parts[1].start_sector != source_parts[1]["start"]
        or target_parts[1].sectors != source_parts[1]["sectors"]
        or target_parts[1].type_id != source_parts[1]["type_id"]
    ):
        raise VerificationError("The card partition table differs from the image")
    if layout.disk_id != source["layout"]["disk_id"]:
        raise VerificationError("The card disk signature differs from the image")

    boot_bytes = source_parts[0]["bytes"]
    with image_path.open("rb", buffering=0) as source_handle, backend.open_read(
        device, 1
    ) as target_handle:
        source_handle.seek(source_parts[0]["start"] * SECTOR)
        remaining = boot_bytes
        source_hash = hashlib.sha256()
        target_hash = hashlib.sha256()
        while remaining:
            amount = min(4 * 1024 * 1024, remaining)
            source_data = source_handle.read(amount)
            target_data = target_handle.read(amount)
            if len(source_data) != amount or len(target_data) != amount:
                raise VerificationError("Could not compare the complete BOOT partition")
            source_hash.update(source_data)
            target_hash.update(target_data)
            remaining -= amount
        if source_hash.digest() != target_hash.digest():
            raise VerificationError("BOOT partition readback differs from the image")
    root_start_bytes = source_parts[1]["start"] * SECTOR
    remaining = root_start_bytes
    source_hash = hashlib.sha256()
    target_hash = hashlib.sha256()
    with image_path.open("rb", buffering=0) as source_handle, backend.open_read(
        device
    ) as target_handle:
        while remaining:
            amount = min(4 * 1024 * 1024, remaining)
            source_data = source_handle.read(amount)
            target_data = target_handle.read(amount)
            if len(source_data) != amount or len(target_data) != amount:
                raise VerificationError("Could not compare the complete pre-rootfs image region")
            source_hash.update(source_data)
            target_hash.update(target_data)
            remaining -= amount
        if source_hash.digest() != target_hash.digest():
            raise VerificationError("Partition table and BOOT region differ from the image")
    journal.event(
        "card_structure_verified",
        boot_partition=True,
        pre_rootfs_region=True,
        image_bytes=image_bytes,
    )


def flash_and_expand(
    backend: Backend,
    device: Device,
    image_path: Path,
    *,
    expected_sha256: str | None,
    journal: RunJournal,
    copy_source: Path | None = None,
    copy_destination: str = "/root/bishe",
    copy_digest: str | None = None,
) -> dict:
    if copy_source is not None:
        copy_destination = validate_destination_string(copy_destination).as_posix()
        if not copy_digest:
            raise SafetyError("Copy source digest is missing from the preflight plan")
    journal.write(
        {
            "device": device.to_dict(),
            "image": str(image_path.resolve()),
            "image_sha256_expected": expected_sha256,
            "copy_source": str(copy_source.expanduser().resolve()) if copy_source else None,
            "copy_destination": copy_destination if copy_source else None,
            "copy_tree_sha256": copy_digest,
        }
    )
    journal.stage("preflight")
    if destination_is_source(image_path, device):
        raise SafetyError("The source image is stored on the target disk")
    inspect = inspect_image(image_path)
    journal.write({"image_bytes": inspect["bytes"], "image_layout": inspect["layout"]})
    journal.stage("hash")
    actual_sha256, actual_bytes = hash_file(
        image_path,
        lambda label, done, total, started: journal.log(
            f"{label}: {done}/{total} bytes"
        ),
    )
    verify_hash(expected_sha256, actual_sha256)
    if actual_bytes != inspect["bytes"]:
        raise VerificationError("Image size changed while hashing")
    journal.write({"image_sha256": actual_sha256})
    refreshed = backend.refresh_device(device.id)
    journal.write({"device_after_preflight": refreshed.to_dict()})
    offline_probe = getattr(backend, "should_use_offline_stage", None)
    offline_runner = getattr(backend, "flash_and_expand_offline", None)
    if callable(offline_probe) and callable(offline_runner) and offline_probe(refreshed):
        return offline_runner(
            refreshed,
            image_path,
            actual_sha256,
            journal,
            copy_source=copy_source,
            copy_destination=copy_destination,
            copy_digest=copy_digest,
        )
    journal.stage("flash")
    journal.log(f"Selected target: {refreshed.path} ({refreshed.id})")
    journal.log(f"Image SHA-256: {actual_sha256}")
    backend.flash(refreshed, image_path, actual_sha256, journal.log)
    verify_written_card(
        backend,
        refreshed,
        image_path,
        inspect["bytes"],
        actual_sha256,
        journal,
    )
    journal.stage("readback_verified")
    journal.log("ALL_IMAGE_BYTES_READBACK_VERIFIED")
    refreshed = backend.refresh_device(device.id)
    journal.write({"device_after_flash": refreshed.to_dict()})
    journal.stage("expand")
    report = backend.expand(refreshed, actual_sha256, journal.log)
    report["image"] = str(image_path.resolve())
    report["image_sha256"] = actual_sha256
    journal.write({"result": report})
    if copy_source is not None:
        journal.stage(
            "copy",
            copy_source=str(copy_source.expanduser().resolve()),
            copy_destination=copy_destination,
            copy_tree_sha256=copy_digest,
        )
        copy_report = backend.install_tree(
            backend.refresh_device(device.id),
            copy_source,
            copy_destination,
            journal.log,
            copy_digest,
        )
        report["copy"] = copy_report
        journal.write({"result": report, "copy_result": copy_report})
        journal.stage("copy_verified")
        journal.log("COPY_VERIFIED")
    journal.write({"result": report})
    journal.complete()
    return report


def resume(
    backend: Backend,
    run_directory: Path,
    journal: RunJournal,
) -> dict:
    del run_directory
    state = journal.state
    if state.get("status") != "failed":
        raise SafetyError("Only a failed run can be resumed")
    if state.get("stage") == "copy_verified":
        report = dict(state.get("result") or {})
        if state.get("copy_source") and "copy" not in report:
            raise SafetyError("The verified copy result is missing from the run record")
        journal.complete()
        return report
    if state.get("stage") in {"readback_verified", "expand", "copy"}:
        preflight = backend.preflight_expand()
        if not preflight["ready"]:
            raise SafetyError(
                "Expansion preflight failed before resuming: " + preflight["detail"]
            )
        device = backend.refresh_device(state["device"]["id"])
        report = dict(state.get("result") or {})
        if state.get("stage") in {"readback_verified", "expand"}:
            journal.log("RESUMING: THE IMAGE WAS ALREADY FULLY VERIFIED")
            journal.stage("expand")
            report = backend.expand(device, state["image_sha256"], journal.log)
            report["image"] = state["image"]
            report["image_sha256"] = state["image_sha256"]
            journal.write({"result": report})
        if state.get("copy_source"):
            if not state.get("copy_tree_sha256"):
                raise SafetyError("The run has a copy stage without a source digest")
            journal.log("RESUMING: COPYING THE DIRECTORY INTO THE ROOT FILESYSTEM")
            journal.stage(
                "copy",
                copy_source=state["copy_source"],
                copy_destination=state["copy_destination"],
                copy_tree_sha256=state["copy_tree_sha256"],
            )
            copy_report = backend.install_tree(
                backend.refresh_device(device.id),
                Path(state["copy_source"]),
                state["copy_destination"],
                journal.log,
                state["copy_tree_sha256"],
            )
            report["copy"] = copy_report
            journal.write({"result": report, "copy_result": copy_report})
            journal.stage("copy_verified")
            journal.log("COPY_VERIFIED")
        journal.write({"result": report})
        journal.complete()
        return report
    raise SafetyError(
        "Automatic resume is only supported after complete readback verification. "
        f"Current stage: {state.get('stage')}"
    )

