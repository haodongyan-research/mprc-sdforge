"""Command-line interface for sdforge."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import sys

from . import __version__
from .core import flash_and_expand, make_plan, resume, select_device
from .errors import SdForgeError
from .fetch import (
    DEFAULT_CONFIG_FILENAME,
    DEFAULT_COPY_SOURCE_REL,
    DEFAULT_IMAGE_REL,
    DEFAULT_IMAGE_SHA256,
    fetch_assets,
)
from .image import hash_file, inspect_image
from .journal import RunJournal


def backend_for_platform():
    if sys.platform.startswith("linux"):
        from .linux import LinuxBackend

        return LinuxBackend()
    if os.name == "nt":
        from .windows import WindowsBackend

        return WindowsBackend()
    raise SdForgeError(
        f"Unsupported platform: {platform.system()}. "
        "Supported platforms are Linux and Windows."
    )


def _human_bytes(value: int) -> str:
    return f"{value / 1000**3:.2f} GB"


def _print_device(device) -> None:
    flags = []
    if device.system_disk:
        flags.append("SYSTEM")
    if device.removable:
        flags.append("removable")
    if device.mountpoints:
        flags.append("mounted")
    suffix = (" [" + ", ".join(flags) + "]") if flags else ""
    print(
        f"{device.id}\n"
        f"  path:      {device.path}\n"
        f"  size:      {_human_bytes(device.size)} ({device.size} bytes)\n"
        f"  bus/model: {device.bus or '-'} / {device.model or '-'}\n"
        f"  serial:    {device.serial or '-'}\n"
        f"  mounts:    {', '.join(device.mountpoints) or '-'}{suffix}"
    )


def cmd_list(args) -> int:
    backend = backend_for_platform()
    devices = backend.list_devices()
    if args.json:
        print(json.dumps([device.to_dict() for device in devices], indent=2))
        return 0
    for index, device in enumerate(devices):
        if index:
            print()
        _print_device(device)
    return 0


def cmd_inspect(args) -> int:
    image = inspect_image(Path(args.image))
    hash_value, _ = hash_file(Path(args.image))
    image["sha256"] = hash_value
    print(json.dumps(image, indent=2))
    return 0


def _print_plan(plan: dict) -> None:
    print(f"Image: {plan['image']['path']}")
    print(f"Image size: {_human_bytes(plan['image']['bytes'])}")
    if plan["image"].get("sha256"):
        print(f"Image SHA-256: {plan['image']['sha256']}")
    dev = plan["device"]
    print(f"Target: {dev['path']}")
    print(f"Target ID: {dev['id']}")
    print(f"Target size: {_human_bytes(dev['size'])}")
    print(f"Target bus/model: {dev.get('bus') or '-'} / {dev.get('model') or '-'}")
    print(f"Target mounts: {', '.join(dev.get('mountpoints') or []) or '-'}")
    exp = plan["expansion"]
    print(
        f"Rootfs: keep sector {exp['keep_start_sector']}, "
        f"grow to sector {exp['new_end_sector']} "
        f"({_human_bytes(exp['new_bytes'])})"
    )
    print(f"Unallocated tail after: {exp['unallocated_tail_bytes_after']} bytes")
    print(f"Expansion environment: {plan['platform_preflight']['detail']}")
    if "copy" in plan:
        copy = plan["copy"]
        print(f"Copy source: {copy['source']}")
        print(f"Copy destination: {copy['destination']}")
        print(
            f"Copy tree: {copy['file_count']} files, "
            f"{copy['directory_count']} directories, "
            f"{copy['symlink_count']} symlinks, "
            f"{_human_bytes(copy['total_bytes'])}"
        )
        print(f"Copy tree SHA-256: {copy['digest']}")


def _confirm_auto_burn(plan: dict) -> bool:
    dev = plan["device"]
    device_path = dev["path"]
    short_name = device_path.rstrip("\\/").rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
    accepted = {device_path, short_name, dev["id"]}
    _print_plan(plan)
    print(
        f"\nWARNING: This will PERMANENTLY ERASE {device_path} "
        f"({_human_bytes(dev['size'])}, bus={dev.get('bus') or '-'}, "
        f"mounts={', '.join(dev.get('mountpoints') or []) or '-'})."
    )
    try:
        answer = input(
            f"Type '{short_name}' (or '{device_path}') to continue, "
            "or press Enter to cancel: "
        ).strip()
    except (EOFError, KeyboardInterrupt):
        print("\nAborted by user.", file=sys.stderr)
        return False
    if answer not in accepted:
        print("Confirmation did not match. Aborted.", file=sys.stderr)
        return False
    return True


def _resolve_inputs(args) -> tuple[Path, str | None, Path | None]:
    if args.image is not None:
        copy_source = (
            None
            if getattr(args, "no_copy", False)
            else (Path(args.copy_source) if args.copy_source else None)
        )
        return Path(args.image), args.sha256, copy_source
    if not DEFAULT_IMAGE_REL.is_file():
        raise SdForgeError(
            f"No --image provided and default image {DEFAULT_IMAGE_REL} was not found.\n"
            "Run `sdforge fetch` first to download the bundled assets, or pass --image."
        )
    sha256 = args.sha256 if args.sha256 is not None else DEFAULT_IMAGE_SHA256
    if getattr(args, "no_copy", False):
        copy_source = None
    elif args.copy_source:
        copy_source = Path(args.copy_source)
    elif DEFAULT_COPY_SOURCE_REL.is_dir():
        copy_source = DEFAULT_COPY_SOURCE_REL
    else:
        copy_source = None
    return DEFAULT_IMAGE_REL, sha256, copy_source


def cmd_fetch(args) -> int:
    info = fetch_assets(
        destination=Path(args.destination),
        server_host=args.server,
        server_port=args.port,
        remote_path=args.remote_path,
        ssh_alias=args.ssh_host,
        user=args.user,
        verify_sha256=None if args.no_verify else args.sha256,
        check_only=args.check,
        config_path=Path(args.config) if args.config else None,
    )
    if args.json or args.check:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_plan(args) -> int:
    backend = backend_for_platform()
    device = select_device(backend, args.device)
    image_path, expected_sha256, copy_source = _resolve_inputs(args)
    plan = make_plan(
        backend,
        device,
        image_path,
        expected_sha256=expected_sha256,
        copy_source=copy_source,
        copy_destination=args.copy_destination,
    )
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    _print_plan(plan)
    return 0


def cmd_burn(args) -> int:
    auto_mode = args.device.lower() == "auto"
    interactive_auto = auto_mode and not args.confirm
    if interactive_auto:
        if not sys.stdin.isatty():
            print(
                "Refusing non-interactive `--device auto` burn without --yes and --confirm DEVICE_ID.\n"
                "Run in an interactive terminal to confirm, or pass --yes --confirm DEVICE_ID.",
                file=sys.stderr,
            )
            return 2
    else:
        if not args.yes:
            print(
                "Refusing a destructive operation without --yes.\n"
                "Run `sdforge plan --device ... --image ...` and review it first.",
                file=sys.stderr,
            )
            return 2
        if not args.confirm:
            print(
                "Refusing a destructive operation without --confirm DEVICE_ID.",
                file=sys.stderr,
            )
            return 2
    image_path, expected_sha256, copy_source = _resolve_inputs(args)
    backend = backend_for_platform()
    device = select_device(backend, args.device)
    plan = make_plan(
        backend,
        device,
        image_path,
        copy_source=copy_source,
        copy_destination=args.copy_destination,
    )
    if interactive_auto:
        if not _confirm_auto_burn(plan):
            return 2
    elif args.confirm != plan["device"]["id"]:
        print(
            "Confirmation did not exactly match the selected device ID:\n"
            + plan["device"]["id"],
            file=sys.stderr,
        )
        return 2
    journal = RunJournal.create(Path(args.output_dir), args.label)
    try:
        result = flash_and_expand(
            backend,
            device,
            image_path,
            expected_sha256=expected_sha256,
            journal=journal,
            copy_source=copy_source,
            copy_destination=args.copy_destination,
            copy_digest=plan.get("copy", {}).get("digest"),
        )
    except KeyboardInterrupt as error:
        journal.fail(RuntimeError("Interrupted by user"))
        journal.log("INTERRUPTED: aborted by user")
        raise SdForgeError("Interrupted by user") from error
    except Exception as error:
        journal.fail(error)
        journal.log(f"FAILED: {error}")
        raise SdForgeError(str(error)) from error
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"RUN_RECORD: {journal.directory}")
    return 0


def cmd_resume(args) -> int:
    backend = backend_for_platform()
    directory = Path(args.run).resolve()
    journal = RunJournal.open(directory)
    if journal.state.get("status") != "failed":
        raise SdForgeError("Only a failed run can be resumed")
    try:
        result = resume(backend, directory, journal)
    except KeyboardInterrupt as error:
        journal.fail(RuntimeError("Interrupted by user"))
        journal.log("RESUME_INTERRUPTED: aborted by user")
        raise SdForgeError("Interrupted by user") from error
    except Exception as error:
        journal.fail(error)
        journal.log(f"RESUME_FAILED: {error}")
        raise SdForgeError(str(error)) from error
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"RUN_RECORD: {directory}")
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="sdforge",
        description=(
            "Safely flash a disk image and expand its two-partition ext4 rootfs. "
            "Every byte is verified by readback."
        ),
    )
    root.add_argument("--version", action="version", version=__version__)
    sub = root.add_subparsers(dest="command", required=True)

    listing = sub.add_parser("list", help="List disks visible on this computer")
    listing.add_argument("--json", action="store_true")
    listing.set_defaults(func=cmd_list)

    inspect = sub.add_parser("inspect", help="Inspect and hash an image without touching a disk")
    inspect.add_argument("--image", required=True)
    inspect.set_defaults(func=cmd_inspect)

    fetch = sub.add_parser(
        "fetch",
        help="Fetch the image and SPEC2017 assets from the lab server using VS Code / SSH config",
    )
    fetch.add_argument(
        "--destination",
        default="assets",
        help="Local directory to sync assets into (default: assets)",
    )
    fetch.add_argument(
        "--server",
        help="Lab server IP or hostname (or set SDFORGE_SERVER / sdforge.fetch.json)",
    )
    fetch.add_argument(
        "--port",
        type=int,
        help="Lab server SSH port (or set SDFORGE_PORT / sdforge.fetch.json)",
    )
    fetch.add_argument(
        "--remote-path",
        help="Remote assets directory on the lab server (or set SDFORGE_REMOTE_PATH / sdforge.fetch.json)",
    )
    fetch.add_argument(
        "--config",
        help=f"Optional local JSON config file (default: ./{DEFAULT_CONFIG_FILENAME} if present)",
    )
    fetch.add_argument(
        "--ssh-host",
        help="Explicit SSH Host alias from ~/.ssh/config (skips auto-discovery)",
    )
    fetch.add_argument(
        "--user",
        help="Explicit SSH username for the lab server (skips auto-discovery)",
    )
    fetch.add_argument(
        "--sha256",
        default=DEFAULT_IMAGE_SHA256,
        help="Expected SHA-256 of the downloaded image",
    )
    fetch.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip SHA-256 verification after transfer",
    )
    fetch.add_argument(
        "--check",
        action="store_true",
        help="Only show the resolved SSH config and transfer command without downloading",
    )
    fetch.add_argument("--json", action="store_true")
    fetch.set_defaults(func=cmd_fetch)

    plan = sub.add_parser("plan", help="Show the exact destructive plan")
    plan.add_argument(
        "--device",
        default="auto",
        help="Target device ID/path, or 'auto' to select the sole SD/USB card (default: auto)",
    )
    plan.add_argument(
        "--image",
        help=f"Path to disk image (default: {DEFAULT_IMAGE_REL} when present)",
    )
    plan.add_argument("--sha256", help="Verify the image SHA-256 while planning")
    plan.add_argument(
        "--copy-source",
        help="Copy these directory contents into the expanded root filesystem",
    )
    plan.add_argument(
        "--copy-destination",
        default="/root/bishe",
        help="Absolute destination inside the root filesystem (default: /root/bishe)",
    )
    plan.add_argument(
        "--no-copy",
        action="store_true",
        help="Do not automatically include bundled assets/bishe when using the default image",
    )
    plan.add_argument("--json", action="store_true")
    plan.set_defaults(func=cmd_plan)

    burn = sub.add_parser("burn", help="Flash, verify and expand")
    burn.add_argument(
        "--device",
        default="auto",
        help="Target device ID/path, or 'auto' to select the sole SD/USB card (default: auto)",
    )
    burn.add_argument(
        "--image",
        help=f"Path to disk image (default: {DEFAULT_IMAGE_REL} when present)",
    )
    burn.add_argument(
        "--copy-source",
        help="Copy these directory contents into the expanded root filesystem",
    )
    burn.add_argument(
        "--copy-destination",
        default="/root/bishe",
        help="Absolute destination inside the root filesystem (default: /root/bishe)",
    )
    burn.add_argument(
        "--no-copy",
        action="store_true",
        help="Do not automatically include bundled assets/bishe when using the default image",
    )
    burn.add_argument("--sha256", help="Fail before writing unless the image hash matches")
    burn.add_argument(
        "--yes",
        action="store_true",
        help="Allow destructive access after reviewing the plan",
    )
    burn.add_argument(
        "--confirm",
        help="Repeat the full device ID from `sdforge plan`",
    )
    burn.add_argument(
        "--output-dir",
        default="sdforge-runs",
        help="Directory in which a new run record is created",
    )
    burn.add_argument("--label", default="sd", help="Short name in the run directory")
    burn.set_defaults(func=cmd_burn)

    restore = sub.add_parser(
        "resume", help="Continue a failed run if full readback had already passed"
    )
    restore.add_argument("--run", required=True)
    restore.set_defaults(func=cmd_resume)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except SdForgeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

