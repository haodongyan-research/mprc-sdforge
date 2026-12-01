"""Crash-tolerant run records and logs."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class RunJournal:
    directory: Path
    state: dict[str, Any]

    @classmethod
    def create(cls, base: Path, label: str) -> "RunJournal":
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", label) is None:
            raise ValueError(
                "Run label must be 1-64 letters, digits, dots, underscores, or hyphens"
            )
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        directory = base / f"{stamp}-{label}"
        directory.parent.mkdir(parents=True, exist_ok=True)
        directory.mkdir(exist_ok=False)
        journal = cls(
            directory,
            {
                "schema": 1,
                "created_at": utc_now(),
                "updated_at": utc_now(),
                "stage": "created",
                "status": "running",
                "events": [],
            },
        )
        journal.save()
        return journal

    @classmethod
    def open(cls, directory: Path) -> "RunJournal":
        state = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        return cls(directory, state)

    @property
    def manifest(self) -> Path:
        return self.directory / "run.json"

    @property
    def log_path(self) -> Path:
        return self.directory / "run.log"

    def save(self) -> None:
        self.state["updated_at"] = utc_now()
        temporary = self.manifest.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(self.state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, self.manifest)

    def event(self, name: str, **data: Any) -> None:
        self.state["events"].append({"at": utc_now(), "event": name, **data})
        self.save()

    def stage(self, name: str, **data: Any) -> None:
        self.state["stage"] = name
        self.state.update(data)
        self.event(f"stage:{name}")

    def write(self, data: dict[str, Any]) -> None:
        self.state.update(data)
        self.save()

    def log(self, message: str) -> None:
        line = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}"
        print(line, flush=True)
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def complete(self) -> None:
        self.state["status"] = "complete"
        self.state["completed_at"] = utc_now()
        self.stage("complete")

    def fail(self, error: BaseException) -> None:
        self.state["status"] = "failed"
        self.state["error"] = str(error)
        self.state["failed_at"] = utc_now()
        self.event("failed", message=str(error))


class Progress:
    def __init__(self, label: str, total: int, emit: callable):
        if total <= 0:
            raise ValueError("Progress total must be positive")
        self.label = label
        self.total = total
        self.emit = emit
        self.started = time.monotonic()
        self.last = 0.0
        self.done = 0

    def add(self, amount: int) -> None:
        self.done += amount
        now = time.monotonic()
        if self.done == self.total or now - self.last >= 5:
            speed = self.done / max(now - self.started, 0.001) / 1024**2
            percent = self.done / self.total if self.total else 1.0
            self.emit(
                f"{self.label}: {self.done}/{self.total} bytes "
                f"({percent:.1%}), {speed:.1f} MiB/s"
            )
            self.last = now

