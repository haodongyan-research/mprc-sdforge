import json

from sdcard_forge.journal import RunJournal


def test_journal_records_stage_and_failure(tmp_path):
    journal = RunJournal.create(tmp_path / "runs", "unit")
    journal.stage("flash")
    try:
        raise RuntimeError("simulated interruption")
    except RuntimeError as error:
        journal.fail(error)
    state = json.loads((journal.directory / "run.json").read_text())
    assert state["status"] == "failed"
    assert state["stage"] == "flash"
    assert state["error"] == "simulated interruption"
    assert any(event["event"] == "failed" for event in state["events"])


def test_journal_creates_nested_output_directory(tmp_path):
    journal = RunJournal.create(tmp_path / "a/b/c", "nested")
    assert journal.directory.is_dir()
    assert journal.manifest.exists()

