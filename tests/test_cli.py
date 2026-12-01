import pytest

from sdcard_forge.cli import main
from sdcard_forge.cli import parser
from sdcard_forge.journal import RunJournal


def test_cli_version(capsys):
    try:
        main(["--version"])
    except SystemExit as exit_:
        assert exit_.code == 0
    assert "0.2.0" in capsys.readouterr().out


def test_burn_requires_yes(reference_image):
    assert main(["burn", "--device", "anything", "--image", str(reference_image)]) == 2


def test_burn_requires_confirm_before_backend(reference_image):
    assert (
        main(
            [
                "burn",
                "--device",
                "anything",
                "--image",
                str(reference_image),
                "--yes",
            ]
        )
        == 2
    )


def test_help_has_all_commands(capsys):
    try:
        parser().parse_args(["--help"])
    except SystemExit as exit_:
        assert exit_.code == 0
    text = capsys.readouterr().out
    for command in ("list", "inspect", "fetch", "plan", "burn", "resume"):
        assert command in text


def test_run_label_cannot_escape_output_directory(tmp_path):
    with pytest.raises(ValueError, match="Run label"):
        RunJournal.create(tmp_path, "../../escape")


def test_plan_and_burn_accept_copy_options(tmp_path):
    source = tmp_path / "bishe"
    parsed = parser().parse_args(
        [
            "burn",
            "--device",
            "device-id",
            "--image",
            "image.img",
            "--copy-source",
            str(source),
            "--copy-destination",
            "/root/bishe",
        ]
    )
    assert parsed.copy_source == str(source)
    assert parsed.copy_destination == "/root/bishe"

    parsed = parser().parse_args(
        [
            "plan",
            "--device",
            "device-id",
            "--image",
            "image.img",
            "--sha256",
            "a" * 64,
        ]
    )
    assert parsed.copy_source is None
    assert parsed.copy_destination == "/root/bishe"
    assert parsed.sha256 == "a" * 64

    default_plan = parser().parse_args(["plan", "--image", "image.img"])
    assert default_plan.device == "auto"
    default_burn = parser().parse_args(["burn", "--image", "image.img"])
    assert default_burn.device == "auto"


def test_auto_burn_requires_tty_when_no_confirm(monkeypatch, reference_image):
    from sdcard_forge import cli

    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert main(["burn", "--device", "auto", "--image", str(reference_image)]) == 2


def test_auto_burn_interactive_confirm_and_cancel(monkeypatch, reference_image, tmp_path):
    from sdcard_forge import cli
    from tests.test_backends import MemoryBackend

    backend = MemoryBackend(reference_image)
    monkeypatch.setattr(cli, "backend_for_platform", lambda: backend)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    # Empty / wrong input cancels before flashing
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    rc = main(
        [
            "burn",
            "--device",
            "auto",
            "--image",
            str(reference_image),
            "--output-dir",
            str(tmp_path / "runs"),
        ]
    )
    assert rc == 2
    assert backend.flashes == 0

    # Typing the short target device name ("mmcblk9") confirms and executes burn
    monkeypatch.setattr("builtins.input", lambda prompt: "mmcblk9")
    rc = main(
        [
            "burn",
            "--device",
            "auto",
            "--image",
            str(reference_image),
            "--output-dir",
            str(tmp_path / "runs"),
        ]
    )
    assert rc == 0
    assert backend.flashes == 1
    assert backend.expands == 1


def test_burn_uses_bundled_default_assets_when_image_omitted(
    monkeypatch, reference_image, tmp_path
):
    import hashlib
    from sdcard_forge import cli
    from tests.test_backends import MemoryBackend

    # Create a fake repo directory with assets/images/debian-boom-stop_1.img and assets/bishe
    repo = tmp_path / "repo"
    img_dir = repo / "assets/images"
    img_dir.mkdir(parents=True)
    default_img = img_dir / "debian-boom-stop_1.img"
    # Hardlink avoids copying 1.5 GB sparse file and works without admin on Windows
    import os

    os.link(reference_image, default_img)
    bishe = repo / "assets/bishe"
    bishe.mkdir(parents=True)
    (bishe / "readckpt.riscv").write_bytes(b"elf")

    from sdcard_forge.image import hash_file

    ref_sha, _ = hash_file(reference_image)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli, "DEFAULT_IMAGE_SHA256", ref_sha)

    backend = MemoryBackend(reference_image)
    monkeypatch.setattr(cli, "backend_for_platform", lambda: backend)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "mmcblk9")

    rc = main(["burn", "--output-dir", str(tmp_path / "runs")])
    assert rc == 0
    assert backend.flashes == 1
    assert backend.expands == 1
    assert backend.copies == 1

