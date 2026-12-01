import struct
from pathlib import Path

import pytest


@pytest.fixture
def reference_image(tmp_path):
    path = tmp_path / "reference.img"
    header = bytearray(512)
    header[:446] = b"B" * 446
    struct.pack_into("<I", header, 440, 0xC3F84A26)
    for offset, boot, type_id, start, sectors in (
        (446, 0x80, 0x0E, 2048, 131072),
        (462, 0, 0x83, 133120, 2938880),
    ):
        header[offset] = boot
        header[offset + 4] = type_id
        struct.pack_into("<II", header, offset + 8, start, sectors)
    header[510:512] = b"\x55\xaa"

    # Keep tests cheap: the partition boundaries only need a sparse file.
    fat = bytearray(512)
    fat[11:13] = b"\x00\x02"
    fat[13] = 4
    fat[14:16] = b"\x04\x00"
    fat[16] = 2
    fat[510:512] = b"\x55\xaa"
    ext4 = bytearray(1024)
    ext4[56:58] = b"\x53\xef"

    with path.open("wb") as handle:
        handle.write(header)
        handle.truncate(1572864000)
        handle.seek(2048 * 512)
        handle.write(fat)
        handle.seek(133120 * 512 + 1024)
        handle.write(ext4)
    return path

