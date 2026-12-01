#!/usr/bin/env sh
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"

python3 - <<'PY'
import sys
if sys.version_info < (3, 10):
    raise SystemExit("Python 3.10 or newer is required")
PY

if command -v apt-get >/dev/null 2>&1; then
    missing=""
    for command in sfdisk partprobe udevadm blkid blockdev dumpe2fs e2fsck resize2fs; do
        if ! command -v "$command" >/dev/null 2>&1; then
            missing=yes
        fi
    done
    if [ -n "$missing" ]; then
        printf '%s\n' "Missing util-linux/parted/fdisk/e2fsprogs tools. Install them with:"
        printf '%s\n' "  sudo apt update && sudo apt install util-linux parted fdisk e2fsprogs"
    fi
fi

printf '%s\n' "Installing mprc-sdforge in .venv..."
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade .
printf '%s\n' "Installed. Run: sudo .venv/bin/sdforge list (or sudo .venv/bin/mprc-sdforge list)"
