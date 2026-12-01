# Windows notes

## PowerShell output and character encoding

The backend runs `powershell.exe` with UTF-8 output. If an older console returns
mangled JSON, use Windows Terminal or PowerShell 7. Do not parse its messages in
another script; use the run record.

## Disk offline

Windows cannot safely write a mounted volume. `sdforge` marks the selected disk
offline, and then brings it online after writing and after WSL expansion. If
another program keeps a volume open, close Explorer, backup tools, and editors
and retry as Administrator.

## WSL raw-disk mount and loop-image fallback

Expansion and the optional directory-copy stage first probe:

```text
wsl --mount \\.\PHYSICALDRIVEn --bare
```

Many built-in SD card readers and removable USB card readers are rejected by
Windows HCS with `Wsl/Service/AttachDisk/MountDisk/HCS/ERROR_INVALID_DRIVE`.
When that happens, `sdforge` automatically falls back to a **WSL 2 loop-image
staging pipeline** (`losetup`):

1. Copies and hashes the base image into a sparse file inside WSL 2 (`/var/tmp`).
2. Attaches it with `losetup --partscan`, expands partition 2 with `sfdisk` and
   `resize2fs`, runs `e2fsck`, and verifies MBR/BOOT/ext4 invariants.
3. Mounts partition 2 inside WSL 2, copies and normalizes `--copy-source`, and
   re-verifies the copied tree read-only.
4. Collects every allocated data extent plus all ext4 metadata block ranges from
   `dumpe2fs`, streams them over a binary pipe to Windows native raw disk I/O
   (`FILE_FLAG_NO_BUFFERING | FILE_FLAG_WRITE_THROUGH`), and reads back every
   written extent to verify its SHA-256 hash before releasing the volume locks.

When `wsl --mount` is supported, the helpers discover the newly attached disk by
its expected byte size and disk signature. If more than one same-sized disk is
attached, disconnect the other one and retry.

## Updating WSL

If `wsl --version` fails, install or update WSL before running a plan. A distro
without `python3`, `losetup`, `sfdisk`, `partprobe`, `blkid`, `dumpe2fs`,
`e2fsck`, `resize2fs`, `mount`, or `umount` is rejected during preflight,
before the card is modified.

## Limitations

Only physical disks reported as USB/SD/MMC/SDBUS are accepted. A USB card reader
that presents a fixed ATA disk may be rejected even though it contains a card.
Built-in card readers that report an unsupported bus are also rejected; this is
intentional until a hardware report justifies a narrower exception.
