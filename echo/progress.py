"""Conversion progress and thread-safe control of an in-flight synthesis."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from threading import Event
from typing import Callable

from echo.errors import SynthesisCancelled

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SpeechProgress:
    """Progress snapshot. Chapter indexes are one-based."""

    stage: str
    chapter: str | None
    chapter_index: int | None
    chapter_count: int
    completed_chars: int
    total_chars: int
    audio_ms: int
    elapsed_seconds: float
    eta_seconds: float | None = None
    reused: int = 0


SpeechEventCallback = Callable[[SpeechProgress], None]


class SpeechControl:
    """Pause or cancel at checkpoints between utterances and pipeline stages.

    An engine request or FFmpeg invocation already in progress can finish.
    Cancelled runs keep completed chunks when a resume directory is configured.
    """

    def __init__(self) -> None:
        self._paused = Event()
        self._cancelled = Event()

    @property
    def paused(self) -> bool:
        return self._paused.is_set() and not self.cancelled

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def pause(self) -> None:
        self._paused.set()

    def resume(self) -> None:
        self._paused.clear()

    def cancel(self) -> None:
        self._cancelled.set()

    async def checkpoint(self) -> None:
        while self.paused:
            await asyncio.sleep(0.05)
        if self.cancelled:
            raise SynthesisCancelled("Conversion cancelled.")


def report_event(callback: SpeechEventCallback | None, event: SpeechProgress) -> None:
    if callback is not None:
        try:
            callback(event)
        except Exception:
            log.exception("Speech event callback raised")
