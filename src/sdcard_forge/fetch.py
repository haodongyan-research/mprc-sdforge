"""Fetch bundled image and SPEC2017 assets from the lab server using VS Code / SSH config."""
from __future__ import annotations

from dataclasses import dataclass
import glob
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import Mapping

from .errors import PlatformError, SdForgeError
from .image import hash_file, verify_hash


DEFAULT_SERVER_PORT = 22
DEFAULT_CONFIG_FILENAME = "sdforge.fetch.json"
DEFAULT_IMAGE_REL = Path("assets/images/debian-boom-stop_1.img")
DEFAULT_COPY_SOURCE_REL = Path("assets/bishe")
DEFAULT_IMAGE_SHA256 = (
    "71c35c035e26c0bd801f0c1db4693bf2b6e4e6fe68542499b6d79e62107d74bb"
)


def load_local_fetch_config(path: Path | None = None) -> dict:
    """Load optional untracked local fetch defaults from sdforge.fetch.json."""
    config_path = path or Path(DEFAULT_CONFIG_FILENAME)
    if not config_path.is_file():
        return {}
    try:
        data = json.loads(strip_jsonc(config_path.read_text(encoding="utf-8-sig")))
    except (OSError, json.JSONDecodeError, ValueError) as error:
        raise SdForgeError(f"Failed to parse {config_path}: {error}") from error
    if not isinstance(data, dict):
        raise SdForgeError(f"{config_path} must contain a JSON object")
    return data


@dataclass(frozen=True)
class SshHostEntry:
    alias: str
    hostname: str | None
    port: int | None
    user: str | None
    identity_files: tuple[str, ...]
    config_file: Path

    @property
    def effective_hostname(self) -> str:
        return self.hostname or self.alias

    @property
    def effective_port(self) -> int:
        return self.port if self.port is not None else 22


def resolve_user_home(*, env: Mapping[str, str] | None = None) -> Path:
    """Return the invoking user's home directory, handling `sudo` on POSIX."""
    environ = env if env is not None else os.environ
    if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
        sudo_user = environ.get("SUDO_USER")
        if sudo_user and sudo_user != "root":
            try:
                import pwd

                return Path(pwd.getpwnam(sudo_user).pw_dir)
            except KeyError:
                pass
    return Path.home()


def strip_jsonc(text: str) -> str:
    """Strip // and /* */ comments and trailing commas from VS Code JSONC files."""
    out: list[str] = []
    in_string = False
    escaped = False
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < length and text[i + 1] == "/":
            i += 2
            while i < length and text[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and i + 1 < length and text[i + 1] == "*":
            i += 2
            while i + 1 < length and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    no_comments = "".join(out)
    # Remove trailing commas before closing } or ]
    return re.sub(r",(\s*[}\]])", r"\1", no_comments)


def discover_vscode_settings_paths(
    home: Path,
    *,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    """Return candidate VS Code / Cursor settings.json paths for the given OS."""
    plat = (platform_name or sys.platform).lower()
    environ = env if env is not None else os.environ
    editors = ("Code", "Code - Insiders", "Cursor", "VSCodium")
    candidates: list[Path] = []
    if plat.startswith("win") or plat == "nt":
        appdata = environ.get("APPDATA")
        base = Path(appdata) if appdata else (home / "AppData" / "Roaming")
        for editor in editors:
            candidates.append(base / editor / "User" / "settings.json")
    elif plat == "darwin":
        base = home / "Library" / "Application Support"
        for editor in editors:
            candidates.append(base / editor / "User" / "settings.json")
    else:
        xdg = environ.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg else (home / ".config")
        for editor in editors:
            candidates.append(base / editor / "User" / "settings.json")
    return candidates


def _expand_config_path(raw: str, home: Path) -> Path:
    text = raw.strip().strip('"').strip("'")
    if text.startswith("~/") or text.startswith("~\\"):
        return home / text[2:]
    if text == "~":
        return home
    return Path(text)


def read_vscode_ssh_config_file(
    settings_path: Path,
    *,
    home: Path,
) -> Path | None:
    try:
        raw = settings_path.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    try:
        data = json.loads(strip_jsonc(raw))
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    configured = data.get("remote.SSH.configFile")
    if not isinstance(configured, str) or not configured.strip():
        return None
    return _expand_config_path(configured, home)


def discover_ssh_config_files(
    home: Path,
    *,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    """Return existing SSH config files in priority order (VS Code custom config first, then ~/.ssh/config)."""
    found: list[Path] = []
    seen: set[Path] = set()
    for settings_path in discover_vscode_settings_paths(
        home, platform_name=platform_name, env=env
    ):
        if not settings_path.is_file():
            continue
        custom = read_vscode_ssh_config_file(settings_path, home=home)
        if custom is not None and custom.is_file():
            resolved = custom.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append(custom)
    default_config = home / ".ssh" / "config"
    if default_config.is_file():
        resolved = default_config.resolve()
        if resolved not in seen:
            seen.add(resolved)
            found.append(default_config)
    return found


def _split_ssh_option(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    # Split key and value on first whitespace or '=' (OpenSSH config syntax)
    match = re.match(r"^([A-Za-z0-9]+)(?:\s*=\s*|\s+)(.+)$", stripped)
    if not match:
        return None
    return match.group(1).lower(), match.group(2).strip()


def _split_tokens(value: str) -> list[str]:
    """Split space-separated tokens while preserving quoted strings and Windows backslashes."""
    tokens: list[str] = []
    current: list[str] = []
    quote: str | None = None
    for ch in value:
        if quote:
            if ch == quote:
                quote = None
            else:
                current.append(ch)
        elif ch in ('"', "'"):
            quote = ch
        elif ch.isspace():
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(ch)
    if current:
        tokens.append("".join(current))
    return tokens


def _unquote(value: str) -> str:
    tokens = _split_tokens(value)
    return tokens[0] if tokens else value.strip()


def parse_ssh_config(
    config_path: Path,
    *,
    home: Path | None = None,
    _seen: set[Path] | None = None,
) -> list[SshHostEntry]:
    """Parse concrete Host blocks from an OpenSSH config file (following Include directives)."""
    base_home = home or Path.home()
    seen = _seen if _seen is not None else set()
    try:
        resolved = config_path.resolve(strict=True)
    except OSError:
        return []
    if resolved in seen:
        return []
    seen.add(resolved)
    try:
        lines = config_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    entries: list[SshHostEntry] = []
    current_aliases: list[str] = []
    current_hostname: str | None = None
    current_port: int | None = None
    current_user: str | None = None
    current_identities: list[str] = []

    def flush() -> None:
        nonlocal current_aliases, current_hostname, current_port, current_user, current_identities
        for alias in current_aliases:
            if any(ch in alias for ch in ("*", "?", "!")) or alias.startswith("!"):
                continue
            entries.append(
                SshHostEntry(
                    alias=alias,
                    hostname=current_hostname,
                    port=current_port,
                    user=current_user,
                    identity_files=tuple(current_identities),
                    config_file=config_path,
                )
            )
        current_aliases = []
        current_hostname = None
        current_port = None
        current_user = None
        current_identities = []

    for raw_line in lines:
        parsed = _split_ssh_option(raw_line)
        if parsed is None:
            continue
        key, value = parsed
        if key == "include":
            for pattern in _split_tokens(value):
                expanded = _expand_config_path(pattern, base_home)
                if not expanded.is_absolute():
                    expanded = config_path.parent / expanded
                for matched in sorted(glob.glob(str(expanded))):
                    entries.extend(
                        parse_ssh_config(Path(matched), home=base_home, _seen=seen)
                    )
        elif key == "host":
            flush()
            current_aliases = _split_tokens(value)
        elif key == "match":
            flush()
        elif current_aliases:
            if key == "hostname" and current_hostname is None:
                current_hostname = _unquote(value)
            elif key == "port" and current_port is None:
                try:
                    current_port = int(_unquote(value))
                except ValueError:
                    pass
            elif key == "user" and current_user is None:
                current_user = _unquote(value)
            elif key == "identityfile":
                current_identities.append(_unquote(value))
    flush()
    return entries


def list_discovered_ssh_hosts(
    *,
    home: Path | None = None,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    config_files: list[Path] | None = None,
) -> list[SshHostEntry]:
    """List all concrete SSH Host entries from VS Code / ~/.ssh/config in priority order."""
    base_home = home or resolve_user_home(env=env)
    files = (
        config_files
        if config_files is not None
        else discover_ssh_config_files(
            base_home, platform_name=platform_name, env=env
        )
    )
    results: list[SshHostEntry] = []
    seen_keys: set[tuple[str, str, int]] = set()
    for cfg in files:
        for entry in parse_ssh_config(cfg, home=base_home):
            key = (entry.alias, entry.effective_hostname.lower(), entry.effective_port)
            if key not in seen_keys:
                seen_keys.add(key)
                results.append(entry)
    return results


def find_matching_ssh_host(
    target_host: str,
    target_port: int | None = None,
    *,
    home: Path | None = None,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    config_files: list[Path] | None = None,
) -> SshHostEntry | None:
    """Find the first SSH Host entry matching the lab server's HostName (and Port if specified)."""
    target_lower = target_host.lower()
    for entry in list_discovered_ssh_hosts(
        home=home, platform_name=platform_name, env=env, config_files=config_files
    ):
        if entry.effective_hostname.lower() != target_lower and entry.alias.lower() != target_lower:
            continue
        if target_port is not None and entry.effective_port != target_port:
            continue
        return entry
    return None


def _default_sudo_identity(home: Path) -> Path | None:
    if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
        for name in ("id_ed25519", "id_rsa", "id_ecdsa"):
            candidate = home / ".ssh" / name
            if candidate.is_file():
                return candidate
    return None


def _rsync_supports_progress2(rsync_bin: str) -> bool:
    try:
        completed = subprocess.run(
            [rsync_bin, "--version"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
    except OSError:
        return False
    match = re.search(r"rsync\s+version\s+(\d+)\.(\d+)", completed.stdout)
    if not match:
        return False
    return (int(match.group(1)), int(match.group(2))) >= (3, 1)


def fetch_assets(
    *,
    destination: Path = Path("assets"),
    server_host: str | None = None,
    server_port: int | None = None,
    remote_path: str | None = None,
    ssh_alias: str | None = None,
    user: str | None = None,
    verify_sha256: str | None = DEFAULT_IMAGE_SHA256,
    check_only: bool = False,
    config_path: Path | None = None,
) -> dict:
    """Download the bundled image and SPEC2017 assets using VS Code / SSH config."""
    local_cfg = load_local_fetch_config(config_path)
    server_host = server_host or os.environ.get("SDFORGE_SERVER") or local_cfg.get("server")
    if server_port is None:
        env_port = os.environ.get("SDFORGE_PORT")
        raw_port = env_port if env_port is not None else local_cfg.get("port")
        if raw_port is not None and str(raw_port).strip():
            try:
                server_port = int(raw_port)
            except ValueError as error:
                raise SdForgeError(f"Invalid SSH port: {raw_port!r}") from error
    remote_path = (
        remote_path
        or os.environ.get("SDFORGE_REMOTE_PATH")
        or local_cfg.get("remote_path")
    )
    ssh_alias = ssh_alias or os.environ.get("SDFORGE_SSH_HOST") or local_cfg.get("ssh_host")
    user = user or os.environ.get("SDFORGE_USER") or local_cfg.get("user")

    home = resolve_user_home()
    if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
        print(
            "Note: `sdforge fetch` does not need sudo; reading SSH config from "
            f"{home}.",
            file=sys.stderr,
        )

    matched: SshHostEntry | None = None
    ssh_config_file: Path | None = None
    use_explicit_port = False
    effective_port = server_port if server_port is not None else DEFAULT_SERVER_PORT

    if ssh_alias:
        ssh_target = ssh_alias
        # If the alias comes from a custom VS Code SSH config file, pass -F automatically
        for candidate in list_discovered_ssh_hosts(home=home):
            if candidate.alias == ssh_alias:
                matched = candidate
                ssh_config_file = candidate.config_file
                break
    elif user and server_host:
        ssh_target = f"{user}@{server_host}"
        use_explicit_port = server_port is not None
    elif server_host:
        matched = find_matching_ssh_host(server_host, server_port, home=home)
        if matched is not None:
            ssh_target = matched.alias
            ssh_config_file = matched.config_file
            print(
                f"Found SSH config in {matched.config_file}: "
                f"Host {matched.alias!r} "
                f"(User={matched.user or '-'}, "
                f"HostName={matched.effective_hostname}, "
                f"Port={matched.effective_port})"
            )
        else:
            if not sys.stdin.isatty():
                raise SdForgeError(
                    f"No SSH config entry found for {server_host}:{effective_port} in "
                    f"VS Code / {home / '.ssh' / 'config'}.\n"
                    "Configure Remote-SSH in VS Code, or pass --user <username> / --ssh-host <alias>."
                )
            print(
                f"No SSH config entry found for {server_host}:{effective_port} "
                f"in VS Code / {home / '.ssh' / 'config'}."
            )
            try:
                entered_user = input(
                    f"Enter your SSH username for {server_host}:{effective_port} "
                    "(press Enter to cancel): "
                ).strip()
            except (EOFError, KeyboardInterrupt) as error:
                raise SdForgeError("Aborted by user.") from error
            if not entered_user:
                raise SdForgeError("Aborted by user.")
            ssh_target = f"{entered_user}@{server_host}"
            use_explicit_port = True
    else:
        discovered = list_discovered_ssh_hosts(home=home)
        if not sys.stdin.isatty():
            raise SdForgeError(
                "No lab server specified. Pass --ssh-host <alias> or --server <host> "
                "(or set SDFORGE_SERVER / sdforge.fetch.json), or run interactively "
                "to pick from VS Code / ~/.ssh/config."
            )
        if discovered:
            print("Discovered SSH hosts from VS Code / ~/.ssh/config:")
            for index, entry in enumerate(discovered, start=1):
                print(
                    f"  [{index}] {entry.alias} "
                    f"(User={entry.user or '-'}, HostName={entry.effective_hostname}, "
                    f"Port={entry.effective_port}, file={entry.config_file})"
                )
            try:
                choice = input(
                    "Select host number [1] (or type user@host, 'q' to cancel): "
                ).strip()
            except (EOFError, KeyboardInterrupt) as error:
                raise SdForgeError("Aborted by user.") from error
            if choice.lower() == "q":
                raise SdForgeError("Aborted by user.")
            if choice == "":
                choice = "1"
            if choice.isdigit() and 1 <= int(choice) <= len(discovered):
                matched = discovered[int(choice) - 1]
                ssh_target = matched.alias
                ssh_config_file = matched.config_file
            elif "@" in choice:
                ssh_target = choice
                use_explicit_port = server_port is not None
            else:
                raise SdForgeError(f"Invalid host selection: {choice!r}")
        else:
            try:
                entered = input(
                    "No SSH hosts found in VS Code / ~/.ssh/config.\n"
                    "Enter user@host (press Enter to cancel): "
                ).strip()
            except (EOFError, KeyboardInterrupt) as error:
                raise SdForgeError("Aborted by user.") from error
            if not entered:
                raise SdForgeError("Aborted by user.")
            ssh_target = entered
            use_explicit_port = server_port is not None

    if not remote_path:
        if not sys.stdin.isatty():
            raise SdForgeError(
                "No remote assets path specified. Pass --remote-path <path> "
                "(or set SDFORGE_REMOTE_PATH / sdforge.fetch.json)."
            )
        try:
            remote_path = input(
                "Enter remote assets directory path on the server "
                "(press Enter to cancel): "
            ).strip()
        except (EOFError, KeyboardInterrupt) as error:
            raise SdForgeError("Aborted by user.") from error
        if not remote_path:
            raise SdForgeError("Aborted by user.")

    ssh_args = ["ssh", "-o", "ClearAllForwardings=yes"]
    if ssh_config_file is not None:
        ssh_args.extend(["-F", str(ssh_config_file)])
    if use_explicit_port:
        ssh_args.extend(["-p", str(effective_port)])
    if not (matched and matched.identity_files):
        sudo_key = _default_sudo_identity(home)
        if sudo_key is not None:
            ssh_args.extend(["-i", str(sudo_key)])

    clean_remote = remote_path.rstrip("/")
    rsync_bin = shutil.which("rsync")
    scp_bin = shutil.which("scp")
    if rsync_bin:
        tool = "rsync"
        ssh_command = " ".join(shlex.quote(arg) for arg in ssh_args)
        progress_flags = (
            ["--partial", "--no-inc-recursive", "--info=progress2"]
            if _rsync_supports_progress2(rsync_bin)
            else ["--partial", "--progress"]
        )
        command = [
            rsync_bin,
            "-avh",
            *progress_flags,
            "-e",
            ssh_command,
            f"{ssh_target}:{clean_remote}/",
            str(destination) + os.sep,
        ]
    elif scp_bin:
        tool = "scp"
        command = [scp_bin, "-r", "-p", "-o", "ClearAllForwardings=yes"]
        if ssh_config_file is not None:
            command.extend(["-F", str(ssh_config_file)])
        if use_explicit_port:
            command.extend(["-P", str(effective_port)])
        if not (matched and matched.identity_files):
            sudo_key = _default_sudo_identity(home)
            if sudo_key is not None:
                command.extend(["-i", str(sudo_key)])
        command.extend([f"{ssh_target}:{clean_remote}/.", str(destination)])
    else:
        raise PlatformError(
            "Neither `rsync` nor `scp` was found in PATH. "
            "Install OpenSSH / rsync and retry."
        )

    info = {
        "tool": tool,
        "ssh_target": ssh_target,
        "ssh_config": str(ssh_config_file) if ssh_config_file else None,
        "remote_path": clean_remote,
        "destination": str(destination.resolve()),
        "command": command,
    }
    if check_only:
        return info

    destination.mkdir(parents=True, exist_ok=True)
    print(f"Syncing assets via {tool} from {ssh_target}:{clean_remote}/ -> {destination}/")
    completed = subprocess.run(command)
    if completed.returncode != 0:
        raise SdForgeError(
            f"Asset transfer failed with exit code {completed.returncode}"
        )

    image_file = destination / "images" / "debian-boom-stop_1.img"
    if verify_sha256 and image_file.is_file():
        print("Verifying downloaded image SHA-256...", flush=True)
        actual_sha256, actual_bytes = hash_file(
            image_file,
            progress=lambda label, done, total, _started: print(
                f"{label}: {done / 1000**2:.1f}/{total / 1000**2:.1f} MB "
                f"({done / total:.1%})",
                flush=True,
            ),
        )
        verify_hash(verify_sha256, actual_sha256)
        info["image_sha256"] = actual_sha256
        info["image_bytes"] = actual_bytes
        print(f"IMAGE_SHA256_VERIFIED: {actual_sha256}")
    return info
