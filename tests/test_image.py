import struct

import pytest

from sdcard_forge.errors import SdForgeError
from sdcard_forge.image import parse_mbr


def make_mbr(entries, disk_id=0xC3F84A26):
    sector = bytearray(512)
    sector[:446] = b"B" * 446
    struct.pack_into("<I", sector, 440, disk_id)
    for index, (boot, type_id, start, sectors) in enumerate(entries):
        offset = 446 + index * 16
        sector[offset] = boot
        sector[offset + 4] = type_id
        struct.pack_into("<II", sector, offset + 8, start, sectors)
    sector[510:512] = b"\x55\xaa"
    return bytes(sector)


def test_parse_two_partition_mbr():
    header = make_mbr(
        [
            (0x80, 0x0E, 2048, 131072),
            (0x00, 0x83, 133120, 2938880),
            (0, 0, 0, 0),
            (0, 0, 0, 0),
        ]
    )
    layout = parse_mbr(header, 1572864000)
    assert f"0x{layout.disk_id:08x}" == "0xc3f84a26"
    assert len(layout.partitions) == 2
    boot, rootfs = layout.partitions
    assert boot.start == 2048
    assert boot.end == 133119
    assert boot.type_id == 0x0E
    assert boot.bootable
    assert rootfs.start == 133120
    assert rootfs.sectors == 2938880
    assert rootfs.type_id == 0x83


def test_rejects_non_mbr():
    with pytest.raises(SdForgeError):
        parse_mbr(b"\0" * 512, 512)


def test_rejects_partition_beyond_image_end():
    header = make_mbr([(0x80, 0x0E, 2048, 1000)])
    with pytest.raises(SdForgeError, match="beyond"):
        parse_mbr(header, (2048 + 1000) * 512 - 512)


def test_rejects_empty_partition_table():
    with pytest.raises(SdForgeError, match="no partitions"):
        parse_mbr(make_mbr([]), 4096 * 512)

