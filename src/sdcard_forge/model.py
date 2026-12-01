"""Platform-neutral descriptions of removable target devices."""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class PartitionView:
    number: int
    node: str
    start_sector: int | None
    sectors: int
    type_id: int | None
    bootable: bool | None = None

    @property
    def bytes_(self) -> int:
        return self.sectors * 512

    def to_dict(self) -> dict:
        result = asdict(self)
        result["bytes"] = self.bytes_
        if self.type_id is not None:
            result["type"] = f"0x{self.type_id:02x}"
        return result


@dataclass(frozen=True)
class ImageLayout:
    disk_id: str | None
    partitions: tuple[PartitionView, ...]

    def to_dict(self) -> dict:
        return {
            "disk_id": self.disk_id,
            "partitions": [part.to_dict() for part in self.partitions],
        }


@dataclass(frozen=True)
class Device:
    id: str
    path: str
    size: int
    platform: str
    bus: str | None = None
    model: str | None = None
    serial: str | None = None
    cid: str | None = None
    removable: bool | None = None
    system_disk: bool = False
    mountpoints: tuple[str, ...] = ()
    partitions: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        result = asdict(self)
        result["mountpoints"] = list(self.mountpoints)
        result["partitions"] = list(self.partitions)
        return result

