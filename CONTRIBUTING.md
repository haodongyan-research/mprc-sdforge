# Contributing

Thanks for helping make card preparation safer and less repetitive.

## Before opening a pull request

1. Describe the platform and card/image layout affected by the change.
2. Run the unit tests:

   ```bash
   python -m pip install -e '.[test]'
   pytest -q
   ```

3. Run a package build:

   ```bash
   python -m pip install build
   python -m build
   ```

   GitHub Actions repeats the unit and packaging checks on Ubuntu and Windows.

4. If the change touches raw-device I/O, state whether it was tested on a real
   card. Do not describe a mocked path as hardware validation.

## Safety rules

Changes that can select or write a disk must preserve:

- explicit rejection of the system/boot disk;
- rejection of internal ATA/NVMe/SCSI targets;
- exact device identity checks before write;
- preflight of the expansion environment before destructive writing;
- source-image fingerprint and SHA-256 checks while writing;
- full readback of all image bytes;
- source-tree digest checks and staged verification before replacing an
  existing directory-copy destination;
- restoration/protection of the MBR bootstrap area when changing the table;
- BOOT partition and filesystem identity checks during expansion;
- a machine-readable run record.

Do not add a force option that skips these checks. If a new disk layout or
filesystem needs support, add a narrowly documented detector and test cases for
rejection as well as success.

## Tests

Unit tests must never select a host disk. Keep destructive smoke tests in a
separate, explicitly documented script and use a removable target.

For platform reports, include the OS version, Python version, card model or
`lsblk`/`Get-Disk` identity, image SHA-256, command used, final run record, and
whether the card booted after removal.

## Code style

Keep the runtime standard-library-only unless a dependency is essential. Error
messages should identify the failed safety check or command without printing
secrets. Use `Path` and bytes consistently, and avoid shell command strings in
the runtime; pass argument lists to `subprocess.run`.
