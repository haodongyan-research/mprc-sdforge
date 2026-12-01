# Changelog

## 0.2.0

- Added an optional post-expansion directory copy with a configurable
  destination inside the expanded ext4 root filesystem.
- Copy sources are hashed before the card is modified; file content, mode,
  size, path structure, and symlink targets are verified in a staged copy.
- Existing destination directories are replaced only after verification and
  restored if the copy or verification fails.
- Added resumable copy stages so a failed directory copy does not require a
  second image flash or expansion.
- Added WSL-based directory copying for the Windows backend.
- Made Simplified Chinese the primary README and retained the English edition.

## 0.1.0

- Added safe disk enumeration for Linux and Windows.
- Added MBR inspection, image hashing, device selection, and an explicit
  destructive-operation plan.
- Added Linux raw writes with direct I/O, source fingerprints, full readback,
  MBR preservation, BOOT verification, partition rescan, and ext4 expansion.
- Added a Windows raw-disk backend with system-disk rejection, offline-mode
  handling, readback verification, and a WSL 2 ext4 expansion bridge.
- Added crash-tolerant run records and a guarded resume path.
- Added a standard-library-only test suite and source/wheel packaging.

Windows physical-device and WSL 2 validation remains required before a stable
release.
