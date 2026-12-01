"""Common interface implemented by each operating-system backend."""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import BinaryIO, Callable

from .model import Device, ImageLayout


class Backend(ABC):
    name: str

    @abstractmethod
    def list_devices(self) -> list[Device]:
        pass

    @abstractmethod
    def refresh_device(self, identity: str) -> Device:
        pass

    @abstractmethod
    def prepare_write(self, device: Device) -> None:
        """Flush and remove user-space holders without destroying another disk."""

    @abstractmethod
    def flash(
        self,
        device: Device,
        image: Path,
        sha256: str,
        log: Callable[[str], None],
    ) -> None:
        """Write exactly the image bytes and verify the same bytes by readback."""

    @abstractmethod
    def inspect_layout(self, device: Device) -> ImageLayout:
        """Return platform-visible partitions, optionally reading their MBR."""

    @abstractmethod
    def expand(self, device: Device, image_sha256: str, log: Callable[[str], None]) -> dict:
        """Grow the image's rootfs partition and filesystem across free space."""

    @abstractmethod
    def install_tree(
        self,
        device: Device,
        source: Path,
        destination: str,
        log: Callable[[str], None],
        expected_digest: str,
    ) -> dict:
        """Copy, verify and finalize a directory tree inside the root filesystem."""

    @abstractmethod
    def open_read(self, device: Device, partition: int | None = None) -> BinaryIO:
        """Open the card or one partition as a seekable, read-only binary stream."""

    def capabilities(self) -> dict:
        return {"flash": True, "expand_ext4": True}

    def preflight_expand(self) -> dict:
        """Check expansion dependencies before a destructive flash starts."""
        return {"ready": True, "detail": "No extra runtime is required."}

