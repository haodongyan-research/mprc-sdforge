# mprc-sdforge

[简体中文](README.md) | [English](README.en.md)

## Background

This project serves students at the **MPRC Lab, School of Computer Science, Peking University**.

For graduation thesis projects in the lab, students need to bring up development boards and run **SPEC** benchmark workloads directly on hardware. Preparing a ready-to-use TF/SD card manually typically involves multiple repetitive and error-prone steps: flashing the OS image, expanding the rootfs partition and ext4 filesystem to the full card capacity, and copying the SPEC binaries and test scripts into the target system.

To streamline this workflow, this repository bundles the board **system image** together with the required **SPEC thesis materials** (`assets/images/` and `assets/bishe/`). Using `mprc-sdforge` (short command `sdforge`), you can turn a **blank TF/SD card** into a fully verified, expanded, and pre-populated boot card ready for on-board thesis experiments in a single command.

## Prerequisites

Before flashing a card, make sure you have the following:

1. **A host computer (choose one)**
   - **Ubuntu / Linux machine (recommended, verified end-to-end on real hardware)**: requires `sudo` privileges, Python 3.10+, `rsync` / OpenSSH, and `util-linux / parted / fdisk / e2fsprogs`.
   - **Windows 10/11 machine with WSL 2 (verified end-to-end on real hardware)**: requires 64-bit Windows, an Administrator PowerShell, Python 3.10+, built-in OpenSSH (`scp`), and **WSL 2** with a Linux distro installed (used for ext4 expansion and rootfs file copying; if the card reader rejects `wsl --mount`, `sdforge` automatically falls back to WSL 2 `losetup` offline staging followed by Windows native raw extent flashing and readback verification).
   - *macOS is not supported.*
2. **SSH access to the lab server (`mprc23`)**
   - The 3.66 GB system image and SPEC2017 checkpoints are hosted on the lab server `mprc23` rather than inside GitHub.
   - If you already connect to `mprc23` via **VS Code Remote-SSH**, `sdforge fetch` automatically discovers your VS Code / `~/.ssh/config` host entry and syncs the files with zero extra configuration.
3. **A blank TF (MicroSD) card and card reader**
   - Either a built-in SD card slot or a USB card reader.
   - **Recommended capacity: >= 8 GB (16 GB / 32 GB+ preferred)** — the base image is ~1.57 GB and the bundled SPEC tree is ~2.08 GB, plus extra headroom for runtime logs (`.runlog`) and OS usage.
   - Flashing **erases all existing data** on the card.
4. **Local disk space on the host**
   - Fetching the image and SPEC2017 assets requires at least **4 GB** of free local disk space.

## Overview

`mprc-sdforge` (CLI: `mprc-sdforge` / `sdforge`) turns the repeated TF/SD-card workflow into one checked operation:

1. Select an SD/USB disk while rejecting the running system disk.
2. Hash the image before modifying the card.
3. Write every image byte using raw disk I/O.
4. Flush and read back every written byte.
5. Grow partition 2 and its ext4 filesystem to the card's full capacity.
6. Optionally copy a local directory (such as the bundled SPEC benchmark tree `assets/bishe`) into the rootfs and verify every entry.
7. Recheck the partition table, root filesystem, boot partition, and free tail.

It has no Python runtime dependencies beyond Python 3.10 or newer.

> **Destructive tool:** writing an image erases the selected TF/SD card. Carefully verify the target device before proceeding (either interactively with `--device auto` or non-interactively with `--confirm DEVICE_ID`).

## Supported layout

The current version intentionally supports one image layout:

- MBR with 512-byte sectors
- exactly two primary partitions
- partition 1: bootable FAT16 LBA (`0x0e`)
- partition 2: Linux ext4 (`0x83`)

Other layouts fail before writing. This narrow rule protects unrelated cards
and makes the expansion step predictable. The source image must be a regular
file and must not be stored on the target disk.

## Platform status

| Platform | Flash and readback | ext4 expansion | Validation status |
| --- | --- | --- | --- |
| Ubuntu/Linux | Native block I/O | `sfdisk` + `e2fsprogs` | Exercised locally |
| Windows 10/11 | Native raw disk I/O | WSL 2 raw-disk bridge / `losetup` loop-image fallback | Verified end-to-end on Windows 11 with a real SD card |

Linux and Windows can both add a directory-copy stage after expansion. Windows
performs that stage through WSL 2 with the same Linux tools used for expansion.

The Ubuntu path is the reference implementation. The Windows backend is kept in
the same repository and uses Windows APIs for writing, but the project should
not claim a tested Windows release until it has passed on a physical Windows
machine with a real card. See [docs/platform-support.md](docs/platform-support.md).

GitHub Actions runs the unit and packaging checks on Ubuntu and Windows. Those
jobs cannot attach a physical card or use administrative raw-disk access.

## Install

### Ubuntu

```bash
sudo apt update
sudo apt install python3 python3-venv util-linux parted fdisk e2fsprogs
sh scripts/install-linux.sh
```

Run disk operations with administrator privileges because raw block devices and
filesystem recovery tools need them:

```bash
sudo .venv/bin/sdforge list
```

### Windows 10/11

Install Python 3.10 or newer and make `py` or `python` available in PowerShell.
Run the installer from a normal PowerShell; it requests elevation itself:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1
```

For ext4 expansion, install WSL 2 and a distribution:

```powershell
wsl --install
wsl -u root -- apt update
wsl -u root -- apt install -y python3 util-linux parted fdisk e2fsprogs
```

Then open **Terminal/PowerShell as Administrator** and run:

```powershell
sdforge list
```

The WSL distro remains active during the operation. Do not shut Windows down
until the tool reports `EXPANSION_VERIFIED`.

## Use

List candidate disks:

```bash
sdforge list
```

The `SYSTEM` flag means the disk contains the running operating system. It is
never an allowed target. A card may appear as `usb`, `sd`, `mmc`, or `sdbus`.

### 1. Fetch the image and SPEC2017 checkpoints (one-time)

For security and licensing reasons, the 3.66 GB system image
(`assets/images/debian-boom-stop_1.img`) and SPEC2017 checkpoints
(`assets/bishe/`) are hosted on the lab server rather than inside this public
repository.

```bash
git clone https://github.com/haodongyan-research/mprc-sdforge.git
cd mprc-sdforge
sh scripts/install-linux.sh

# Interactive fetch: automatically lists SSH hosts from your VS Code / ~/.ssh/config;
# press Enter to select the lab server and enter the shared assets path (live progress
# & resume supported, no sudo needed)
.venv/bin/sdforge fetch
```

You can also pass flags directly or place an untracked `sdforge.fetch.json`
(gitignored) in the repository root for zero-argument `.venv/bin/sdforge fetch`:

```json
{
  "server": "<lab-server-ip>",
  "port": 22,
  "remote_path": "<shared-assets-path>"
}
```

```bash
# CLI flags (auto-matches your VS Code / ~/.ssh/config entry):
.venv/bin/sdforge fetch --server <lab-server-ip> --port <ssh-port> --remote-path <shared-assets-path>

# Preview the resolved SSH config and sync command without downloading:
.venv/bin/sdforge fetch --check
```

### 2. Flash a card in one command

Once `assets/` is downloaded, insert a blank TF/SD card (making sure it is the
only removable SD/USB card attached) and run:

```bash
sudo .venv/bin/sdforge burn
```

This automatically selects the sole SD/USB card (`--device auto`), pins
`assets/images/debian-boom-stop_1.img` with its expected SHA-256
(`71c35c035e26c0bd801f0c1db4693bf2b6e4e6fe68542499b6d79e62107d74bb`), includes
`assets/bishe` -> `/root/bishe`, prints the full plan, and asks you to type the
short target name (for example `mmcblk0`) to confirm before erasing the card.

To preview without writing:

```bash
sudo .venv/bin/sdforge plan
```

### 3. Explicit device or custom image

When multiple removable disks are attached, when flashing a custom image, or
when running non-interactively, pass the exact device ID from `sdforge list`
together with `--yes --confirm`:

```bash
sudo sdforge plan \
  --device DEVICE_ID_FROM_LIST \
  --image assets/images/debian-boom-stop_1.img \
  --sha256 71c35c035e26c0bd801f0c1db4693bf2b6e4e6fe68542499b6d79e62107d74bb \
  --copy-source assets/bishe \
  --copy-destination /root/bishe
```

Inspect an image without touching a disk:

```bash
sdforge inspect --image /path/to/image.img
```

Preview the selected card and exact partition boundaries:

```bash
sudo sdforge plan \
  --device DEVICE_ID_FROM_LIST \
  --image /path/to/image.img \
  --copy-source /path/to/project \
  --copy-destination /root/bishe
```

Burn only after reviewing the plan. The `--sha256` value is optional; when
provided, it pins the approved source:

```bash
sudo sdforge burn \
  --device DEVICE_ID_FROM_LIST \
  --image /path/to/image.img \
  --copy-source /path/to/project \
  --copy-destination /root/bishe \
  --sha256 71c35c035e26c0bd801f0c1db4693bf2b6e4e6fe68542499b6d79e62107d74bb \
  --yes \
  --confirm DEVICE_ID_FROM_LIST
```

`--copy-source` copies the directory's contents. If the source contains
`readckpt.riscv` and `extract_rate/`, those entries appear directly inside
`/root/bishe`; `/root/bishe/bishe` is not created. Modes, sizes, SHA-256 hashes,
directory structure, and symlink targets are verified. The tool builds and
verifies a staged copy on the target filesystem before replacing `/root/bishe`,
so a failed copy preserves any previous destination.

`--copy-destination` defaults to `/root/bishe` and may be omitted. The source
tree is hashed again when the copy stage starts. If it changed after planning,
the already flashed and expanded card stops at stage `copy`; `resume` retries
only the copy and does not flash the image again after the source is restored
to the planned contents.

A successful run prints `EXPANSION_VERIFIED` and a run-record path. The record
contains the selected device, image metadata, directory digest, every stage,
failures, and the final capacity report. A copy run also prints
`COPY_VERIFIED`. Keep the record with the image if you distribute cards.

If expansion or copying fails after the complete image readback has passed,
reconnect the same card and continue from the failed stage:

```bash
sudo sdforge resume --run sdforge-runs/YYYYMMDD-HHMMSS-label
```

Resume never rewrites an image. It still refuses runs that had not reached full
readback verification, and reuses the verified image and expanded filesystem
once those stages have passed.

## Using bishe (SPEC2017 Checkpoints) after booting the board

The bundled `assets/bishe` tree (copied to `/root/bishe` on the board) contains **SPEC CPU 2017 checkpoints (slices)** along with `readckpt.riscv` and the accompanying run/verification scripts under `extract_rate/`.

After creating a card from the bundled assets and booting the board, enter `/root/bishe` and confirm the assets are present:

```bash
cd /root/bishe
ls -l
ls extract_rate
```

The three top-level Shell scripts and `readckpt.riscv` have separate roles:

| Command | Purpose |
| --- | --- |
| `./run-readckpt-all.sh` | Run every benchmark, read its `.info` and executable, and produce `.runlog` files |
| `./run-readckpt-all.sh remain` | Run only benchmarks that do not have a `.runlog` yet |
| `./check_runlogs.sh` | Require a complete, correctly formatted `.runlog` for every benchmark |
| `./delete_runlogs.sh` | Remove all benchmark `.runlog` files before a clean rerun |

Start with the full pass:

```bash
cd /root/bishe
./run-readckpt-all.sh
```

The script enters each `extract_rate/<benchmark>/` directory. Each benchmark
has a 660-second timeout by default, followed by a 10-second grace period
before it is forcibly stopped. Change those limits with environment variables:

```bash
READCKPT_TIMEOUT=1200 READCKPT_KILL_AFTER=20 ./run-readckpt-all.sh
```

When a benchmark succeeds, its directory contains a valid `.runlog`. If the SSH
session drops, the board restarts, or a run times out, resume the remaining
work with:

```bash
cd /root/bishe
./run-readckpt-all.sh remain
```

The remain mode skips a benchmark whenever any `.runlog` exists, including an
empty or partial file left by a timeout. Check the current set before resuming:

```bash
cd /root/bishe
./check_runlogs.sh
```

If the report contains `MISSING` or `INVALID` and you want to regenerate all
results, remove the old runlogs and perform a full pass:

```bash
./delete_runlogs.sh
./run-readckpt-all.sh
```

You can instead remove only the invalid files named by the checker and then run
`./run-readckpt-all.sh remain` again. After the remaining benchmarks finish,
run the final validation:

```bash
cd /root/bishe
./check_runlogs.sh
```

The checker requires at least one valid `.runlog` in every benchmark directory.
A valid file has one `max_inst` record followed by 64 numbered `event` records,
65 lines in total. A complete valid set returns exit status `0`. This command
runs the remaining work and blocks on the validation result:

```bash
./run-readckpt-all.sh remain && ./check_runlogs.sh && echo "ALL_BENCHMARKS_VALID"
```

To discard the current results and run all benchmarks again:

```bash
cd /root/bishe
./delete_runlogs.sh
./run-readckpt-all.sh
```

`.runlog` files are generated outputs and are not included in the published
`extract_rate/` tree. Keep each benchmark's `.info` and executable file;
without them, the script reports `no .info file` or `no executable found` and
skips that benchmark.

## Windows disk details

Pair the expected disk before running the command:

```powershell
Get-Disk
```

`sdforge` takes the disk offline while writing, then brings it back online after
the raw write. Expansion is delegated to WSL 2, which mounts the whole disk with
`--bare`; this avoids exposing ext4 to Windows. The helper checks the MBR,
partition 2 boundaries, ext4 UUID/features/state, BOOT hashes, and the absence
of tail space before reporting success.

See [docs/windows.md](docs/windows.md) for troubleshooting.

## Development

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
pytest -q
python -m build
```

Unit tests use a sparse sample image and never require an attached card. A real
card test is deliberate and separate because it erases the target. Contributions
should include the platform and whether hardware was used. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## Design limits

- Images are written from byte zero and do not preserve old card contents.
- The full image is read back, including any zeros represented by partition
  gaps; this is slower than unchecked flashing but catches storage faults.
- A directory copy needs room for both the source data and its staged copy.
  The free-space check uses the space remaining after existing allocations and
  keeps a filesystem reserve. An old destination is retained until the new copy
  verifies.
- Expansion assumes partition 2 starts early in the card and may legally grow
  through the last sector. Images with trailing metadata or a third partition
  are rejected.
- The Linux device snapshot must remain unchanged during write. If the card
  disappears or a different card appears, the run fails.
- The Windows implementation requires tests on real hardware before it is
  advertised as production-ready.

## Maintenance and Support

- **The author does not provide ongoing maintenance or technical support** for this project; it is shared as-is for reference and reuse by MPRC students.
- This tool simply automates flashing the image, expanding rootfs, and copying the SPEC2017 checkpoints. **If you are able to flash and prepare the card yourself, it is best to do it hands-on** and troubleshoot environment issues independently.

Licensed under the MIT License.

Licensed under the MIT License.
