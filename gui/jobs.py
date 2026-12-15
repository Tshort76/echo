"""The conversion queue: jobs waiting behind the one being converted.

"Create audiobook" enqueues rather than refusing while a conversion runs; the
main window drains the queue one job at a time. Serial is deliberate: within a
book the synthesizer already runs ``engine.max_concurrency`` requests at once,
so a second simultaneous book would double the pressure on the same endpoint
without adding throughput.

This module is pure model — what is waiting, what is converting — so it can be
tested without starting workers. The widgets live in ``gui.app``.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

from PySide6.QtCore import QObject, Signal


def write_private_json(path: Path, value) -> None:
    """Atomically store local settings or queued text in an owner-only file."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(value, handle, ensure_ascii=False)
            handle.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


@dataclass(slots=True)
class ConversionJob:
    """One queued conversion: a display name plus ``ConversionWorker`` kwargs."""

    name: str
    params: dict = field(default_factory=dict)

    @property
    def output_path(self) -> str:
        return str(self.params.get("output_path", ""))

    @property
    def detail(self) -> str:
        """One line for tooltips: what will be made, with what."""
        engine = self.params.get("engine") or "default engine"
        voice = self.params.get("voice") or "default voice"
        fmt = (self.params.get("fmt") or "").upper()
        bits = " · ".join(p for p in (engine, voice, fmt) if p)
        return f"{bits} → {self.output_path}"


class ConversionQueue(QObject):
    """Pending jobs plus the one currently converting.

    Emits ``changed`` on every mutation, so the queue button's count and an open
    queue dialog stay live without polling.
    """

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pending: list[ConversionJob] = []
        self.current: ConversionJob | None = None

    @property
    def pending(self) -> tuple[ConversionJob, ...]:
        return tuple(self._pending)

    def __len__(self) -> int:
        return len(self._pending)

    def add(self, job: ConversionJob) -> None:
        self._pending.append(job)
        self.changed.emit()

    def remove(self, index: int) -> None:
        if 0 <= index < len(self._pending):
            del self._pending[index]
            self.changed.emit()

    def clear_pending(self) -> None:
        if self._pending:
            self._pending.clear()
            self.changed.emit()

    def pop_next(self) -> ConversionJob | None:
        """Promote the first waiting job to ``current``; None if nothing waits."""
        if not self._pending:
            return None
        self.current = self._pending.pop(0)
        self.changed.emit()
        return self.current

    def finish_current(self) -> None:
        self.current = None
        self.changed.emit()

    def defer_current(self) -> None:
        if self.current is not None:
            self._pending.insert(0, self.current)
            self.finish_current()

    def save(self, path: Path) -> None:
        jobs = [self.current, *self._pending] if self.current else self._pending
        if not jobs:
            path.unlink(missing_ok=True)
            return
        write_private_json(path, [asdict(job) for job in jobs])

    def restore(self, path: Path) -> None:
        if not path.is_file():
            return
        from echo_app.narration import PreparedChapter, PreparedDocument

        jobs = []
        for raw in json.loads(path.read_text(encoding="utf-8")):
            job = ConversionJob(**raw)
            if prepared := job.params.get("prepared"):
                prepared["chapters"] = [PreparedChapter(**chapter) for chapter in prepared["chapters"]]
                job.params["prepared"] = PreparedDocument(**prepared)
            jobs.append(job)
        self._pending.extend(jobs)
        self.changed.emit()

    def holds_output(self, output_path: str) -> bool:
        """Is some queued (or running) job already writing to this path?

        Guards the easiest mistake: clicking "Create audiobook" twice queues the
        same book twice, and the second run would clobber the first's output.
        """
        jobs = list(self._pending) + ([self.current] if self.current else [])
        return any(Path(j.output_path).expanduser().resolve() == Path(output_path).expanduser().resolve() for j in jobs)
