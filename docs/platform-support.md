# Platform support

## Ubuntu and Linux

The Linux backend is the reference implementation. It uses:

- `lsblk` and sysfs for disk identity
- direct `O_DIRECT` block writes
- `sfdisk` for MBR updates
- `partprobe` and `udevadm` for partition rescanning
- `dumpe2fs`, `e2fsck`, and `resize2fs` for ext4
- `mount` and `umount` for the optional directory-copy stage

Ubuntu 22.04/24.04 should work with Python 3.10+, `util-linux`, `parted`,
`fdisk`, and `e2fsprogs`. The command requires root because it opens a block device for raw
writing and runs `e2fsck`.

The tool supports the two-partition MBR layout described in the README. It does
not attempt GPT, multi-partition images, or non-ext4 filesystems. Partition 2
must remain the final expandable region.

## Windows 10/11

The Windows backend uses PowerShell/CIM for enumeration and Windows native
raw-disk I/O for writing. Before writing, it:

- rejects Windows `IsSystem` and `IsBoot` disks;
- checks that the target bus is `usb`, `sd`, `mmc`, or `sdbus`;
- takes the target disk offline for exclusive access;
- verifies every byte after flushing;
- brings the disk online again.

Expansion and the optional directory-copy stage are performed inside WSL 2.
The WSL helpers need Python 3,
`util-linux`, `e2fsprogs`, and `udevadm` (provided by the `systemd` package on
Ubuntu/Debian distributions). Install them as root:

```powershell
wsl --install
wsl -u root -- apt update
wsl -u root -- apt install -y python3 util-linux e2fsprogs systemd
```

The helper locates the newly attached disk by capacity, checks the expected MBR
and ext4 identity, changes only partition 2, restores the MBR bootstrap area,
rescans partitions, grows ext4, and verifies that the tail is empty.

When `--copy-source` is supplied, a second WSL helper mounts partition 2,
stages the directory contents on that filesystem, verifies paths, modes, file
sizes, SHA-256 hashes, and symlink targets, then remounts read-only for another
verification pass. It removes an old destination only after that pass succeeds.

### Validation boundary

The project includes mocked tests for device selection and resumability, but
Windows raw-device and WSL behavior cannot be exercised on Linux. Before calling
Windows production-ready, maintainers need a run on a physical Windows 10/11
system with:

1. a real SD card of a known capacity;
2. a copy of the intended image;
3. WSL 2 installed with the tools above;
4. an administrator terminal;
5. a successful `sdforge plan` and `sdforge burn`;
6. removal of the card and a boot test on the target hardware.

The Windows reviewer should attach the `run.json` and final capacity report to
the repository issue or release note. Never attach the image if it contains
private data.

## Other operating systems

macOS is not supported in 0.2.0. Linux file operation commands and Windows raw
disk APIs are platform-specific; adding a backend requires a new device
enumerator, raw writer, and ext4 tool path with tests.
