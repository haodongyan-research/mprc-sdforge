from pathlib import Path
from types import SimpleNamespace

import pytest

from sdcard_forge import fetch
from sdcard_forge.errors import SdForgeError


TEST_SERVER = "192.0.2.10"
TEST_PORT = 2222
TEST_REMOTE = "/srv/mprc-sdforge/assets"


def test_strip_jsonc_preserves_urls_and_handles_comments_and_trailing_commas():
    raw = """
    {
      // VS Code Remote SSH config
      "remote.SSH.configFile": "C:\\\\Users\\\\alice\\\\.ssh\\\\custom_config",
      /* block comment with "quotes" inside */
      "proxy": "http://127.0.0.1:7897",
    }
    """
    import json

    parsed = json.loads(fetch.strip_jsonc(raw))
    assert parsed["remote.SSH.configFile"] == r"C:\Users\alice\.ssh\custom_config"
    assert parsed["proxy"] == "http://127.0.0.1:7897"


def test_discover_vscode_settings_paths_per_platform(tmp_path):
    linux_paths = fetch.discover_vscode_settings_paths(
        tmp_path, platform_name="linux", env={}
    )
    assert tmp_path / ".config/Code/User/settings.json" in linux_paths
    assert tmp_path / ".config/Cursor/User/settings.json" in linux_paths

    win_appdata = tmp_path / "Roaming"
    win_paths = fetch.discover_vscode_settings_paths(
        tmp_path, platform_name="win32", env={"APPDATA": str(win_appdata)}
    )
    assert win_appdata / "Code/User/settings.json" in win_paths
    assert win_appdata / "Cursor/User/settings.json" in win_paths

    mac_paths = fetch.discover_vscode_settings_paths(
        tmp_path, platform_name="darwin", env={}
    )
    assert tmp_path / "Library/Application Support/Code/User/settings.json" in mac_paths


def test_vscode_custom_ssh_config_takes_priority_over_default(tmp_path):
    custom_cfg = tmp_path / "custom_ssh_config"
    custom_cfg.write_text(
        f"""
Host mprc-custom
    HostName {TEST_SERVER}
    Port {TEST_PORT}
    User alice
    RemoteForward 18845 127.0.0.1:7897
""",
        encoding="utf-8",
    )
    default_cfg = tmp_path / ".ssh/config"
    default_cfg.parent.mkdir(parents=True)
    default_cfg.write_text(
        f"""
Host {TEST_SERVER}
    HostName {TEST_SERVER}
    Port {TEST_PORT}
    User bob
""",
        encoding="utf-8",
    )
    import json

    settings = tmp_path / ".config/Code/User/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        f'{{\n  // custom ssh config\n  "remote.SSH.configFile": {json.dumps(str(custom_cfg))},\n}}\n',
        encoding="utf-8",
    )

    matched = fetch.find_matching_ssh_host(
        TEST_SERVER,
        TEST_PORT,
        home=tmp_path,
        platform_name="linux",
        env={},
    )
    assert matched is not None
    assert matched.alias == "mprc-custom"
    assert matched.user == "alice"
    assert matched.config_file == custom_cfg


def test_parse_ssh_config_supports_includes_and_windows_backslashes(tmp_path):
    inc_dir = tmp_path / ".ssh/conf.d"
    inc_dir.mkdir(parents=True)
    (inc_dir / "lab.conf").write_text(
        f"""
Host mprc-lab
    HostName={TEST_SERVER}
    Port {TEST_PORT}
    User student1
    IdentityFile "C:\\Users\\student1\\.ssh\\id_ed25519"
""",
        encoding="utf-8",
    )
    main_cfg = tmp_path / ".ssh/config"
    main_cfg.write_text(
        """
Include conf.d/*.conf

Host *
    ServerAliveInterval 60
""",
        encoding="utf-8",
    )

    entries = fetch.parse_ssh_config(main_cfg, home=tmp_path)
    assert len(entries) == 1
    assert entries[0].alias == "mprc-lab"
    assert entries[0].user == "student1"
    assert entries[0].port == TEST_PORT
    assert entries[0].identity_files == (r"C:\Users\student1\.ssh\id_ed25519",)


def test_fetch_assets_uses_rsync_with_clear_forwardings_and_local_config(
    monkeypatch, tmp_path
):
    cfg = tmp_path / ".ssh/config"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        f"""
Host mprc-lab
    HostName {TEST_SERVER}
    Port {TEST_PORT}
    User student1
    RemoteForward 18845 127.0.0.1:7897
""",
        encoding="utf-8",
    )
    local_json = tmp_path / "sdforge.fetch.json"
    local_json.write_text(
        f'{{"server": "{TEST_SERVER}", "port": {TEST_PORT}, "remote_path": "{TEST_REMOTE}"}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(fetch, "resolve_user_home", lambda env=None: tmp_path)
    monkeypatch.setattr(
        fetch.shutil,
        "which",
        lambda name: "/usr/bin/rsync" if name == "rsync" else None,
    )
    ran = []

    def fake_run(cmd):
        ran.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(fetch, "_rsync_supports_progress2", lambda _bin: True)
    monkeypatch.setattr(fetch.subprocess, "run", fake_run)
    dest = tmp_path / "assets"
    info = fetch.fetch_assets(
        destination=dest,
        verify_sha256=None,
        config_path=local_json,
    )

    assert info["tool"] == "rsync"
    assert info["ssh_target"] == "mprc-lab"
    assert ran and ran[0][0] == "/usr/bin/rsync"
    assert "--partial" in ran[0]
    assert "--info=progress2" in ran[0]
    assert "--no-inc-recursive" in ran[0]
    import shlex

    ssh_cmd = ran[0][ran[0].index("-e") + 1]
    assert "ClearAllForwardings=yes" in ssh_cmd
    assert f"-F {shlex.quote(str(cfg))}" in ssh_cmd
    assert ran[0][-2] == f"mprc-lab:{TEST_REMOTE}/"


def test_fetch_assets_interactive_picker_from_vscode_ssh_config(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / ".ssh/config"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        f"""
Host mprc-lab
    HostName {TEST_SERVER}
    Port {TEST_PORT}
    User student1
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(fetch, "resolve_user_home", lambda env=None: tmp_path)
    monkeypatch.setattr(fetch.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(
        fetch.shutil,
        "which",
        lambda name: "/usr/bin/rsync" if name == "rsync" else None,
    )
    monkeypatch.setattr(fetch, "_rsync_supports_progress2", lambda _bin: True)
    answers = iter(["", TEST_REMOTE])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))

    info = fetch.fetch_assets(destination=tmp_path / "assets", check_only=True)
    assert info["ssh_target"] == "mprc-lab"
    assert info["remote_path"] == TEST_REMOTE


def test_fetch_assets_falls_back_to_scp_when_rsync_missing(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fetch, "resolve_user_home", lambda env=None: tmp_path)
    monkeypatch.setattr(
        fetch.shutil,
        "which",
        lambda name: "C:\\Windows\\System32\\OpenSSH\\scp.exe" if name == "scp" else None,
    )
    info = fetch.fetch_assets(
        destination=tmp_path / "assets",
        server_host=TEST_SERVER,
        server_port=TEST_PORT,
        remote_path=TEST_REMOTE,
        user="alice",
        check_only=True,
    )
    assert info["tool"] == "scp"
    assert "-P" in info["command"]
    assert str(TEST_PORT) in info["command"]
    assert "ClearAllForwardings=yes" in " ".join(info["command"])


def test_fetch_assets_non_interactive_without_config_errors(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fetch, "resolve_user_home", lambda env=None: tmp_path)
    monkeypatch.setattr(fetch.sys.stdin, "isatty", lambda: False)
    with pytest.raises(SdForgeError, match="No lab server specified"):
        fetch.fetch_assets(destination=tmp_path / "assets", check_only=True)
