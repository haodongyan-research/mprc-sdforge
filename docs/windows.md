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

## WSL raw-disk mount

Expansion and the optional directory-copy stage use:

```text
wsl --mount \\.\PHYSICALDRIVEn --bare
```

This requires WSL 2. The helpers discover the newly appeared disk by its
expected byte size. If more than one same-sized disk is attached, disconnect the
other one and retry. The directory-copy helper mounts partition 2 read/write,
stages and hashes the new tree, remounts read-only for verification, and
removes the old destination only after verification.

## Updating WSL

If `wsl --version` fails, install or update WSL before running a plan. A distro
without `python3`, `sfdisk`, `partprobe`, `udevadm`, `blkid`, `dumpe2fs`,
`e2fsck`, `resize2fs`, `mount`, or `umount` is rejected during preflight,
before the card is modified.

## Limitations

Only physical disks reported as USB/SD/MMC/SDBUS are accepted. A USB card reader
that presents a fixed ATA disk may be rejected even though it contains a card.
Built-in card readers that report an unsupported bus are also rejected; this is
intentional until a hardware report justifies a narrower exception.
