"""The library's entry point: titled chapters of text in, one chaptered audio file out.

    speak_chapters([Chapter("Opening", text), ...], out_path, engine="edge")

The caller decides what is said and where the chapters fall; echo decides how it
is spoken and how the file is built. Each chapter is split to the engine's size
limit on its own, so no chunk straddles two chapters and every chapter mark lands
exactly on its boundary.

``speak_script`` is the same pipeline for a caller that has already built a
:class:`~echo.script.Script` — the app does, because it normalizes text chunk by
chunk before synthesis.
"""

from __future__ import annotations

import asyncio
import logging
import math
import shutil
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from echo import defaults
from echo.audio import assemble as asm
from echo.audio.assemble import FORMATS, ChapterMark
from echo.audio.chunk_cache import clean_resume
from echo.audio.engines import SpeechEngine, get_engine
from echo.audio.mp3_utils import add_meta_fields
from echo.audio.tts import ProgressCallback, synthesize_script
from echo.errors import AssemblyError
from echo.progress import SpeechControl, SpeechEventCallback, SpeechProgress, report_event
from echo.script import Script, ScriptChapter, Segment, Utterance
from echo.text import split_text

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Chapter:
    """One titled span of plain text. Becomes one chapter mark in the output."""

    title: str
    text: str


@dataclass(slots=True)
class SpeechResult:
    """What a finished call produced."""

    path: Path
    #: One per chapter, in the output file's timeline (speed already applied).
    #: Each unpacks as ``(title, start_ms, end_ms)``.
    chapters: list[ChapterMark]
    duration_ms: int
    #: Path of the ``.srt`` transcript, when one was asked for and the engine
    #: reported timings.
    transcript: Path | None = None
    engine: str = ""
    voice: str = ""
    segments: int = 0
    stage_seconds: dict[str, float] = field(default_factory=dict)
    reused: int = 0


def script_from_chapters(chapters: list[Chapter], max_chars: int, title: str = None, author: str = None) -> Script:
    """Split each chapter's text into utterances no longer than ``max_chars``."""
    out: list[ScriptChapter] = []
    for chapter in chapters:
        pieces = split_text(chapter.text, max_chars)
        if not pieces:
            raise ValueError(f"Chapter '{chapter.title}' has no text to speak")
        out.append(ScriptChapter(title=chapter.title, utterances=[Utterance(p) for p in pieces]))
    if not out:
        raise ValueError("No chapters to speak")
    return Script(chapters=out, title=title, author=author)


def _resolve_engine(engine: str | SpeechEngine | None) -> SpeechEngine:
    return engine if isinstance(engine, SpeechEngine) else get_engine(engine)


def _resolve_format(out_path: Path, fmt: str | None) -> str:
    fmt = (fmt or out_path.suffix).lower().lstrip(".")
    if fmt not in FORMATS:
        raise ValueError(f"Cannot tell the output format from '{out_path.name}'. Use a .mp3 or .m4b path, or pass fmt.")
    return fmt


async def aspeak_script(
    script: Script,
    out_path: str | Path,
    *,
    engine: str | SpeechEngine = None,
    voice: str = None,
    speed: float = None,
    fmt: str = None,
    title: str = None,
    author: str = None,
    cover: str | Path = None,
    bitrate: str = None,
    work_dir: str | Path = None,
    resume_dir: str | Path = None,
    transcript: bool = False,
    max_retries: int = None,
    retry_backoff: float = None,
    on_progress: ProgressCallback = None,
    on_event: SpeechEventCallback | None = None,
    control: SpeechControl | None = None,
    cache_dir: str | Path | None = None,
) -> SpeechResult:
    """Synthesize a prepared Script into one chaptered file. See :func:`speak_chapters`."""
    resolved = _resolve_engine(engine)
    resolved.check_available()
    voice = voice or resolved.default_voice()
    speed = defaults.SPEED if speed is None else speed
    if not math.isfinite(speed) or speed <= 0:
        raise ValueError("Speech speed must be a finite positive number")
    out_path = Path(out_path).expanduser()
    fmt = _resolve_format(out_path, fmt)
    out_path = out_path.with_suffix(f".{fmt}")
    title = title or script.title
    author = author or script.author

    # Scratch always goes in a private directory that is removed when the call ends.
    # Chunks go there too, unless the caller opted into resuming across calls.
    if work_dir is not None:
        Path(work_dir).mkdir(parents=True, exist_ok=True)
    if control is not None:
        await control.checkpoint()
    scratch = Path(tempfile.mkdtemp(prefix="echo-", dir=work_dir))
    chunks_dir = Path(resume_dir).expanduser() if resume_dir is not None else scratch / "chunks"
    started = time.monotonic()
    stage_seconds: dict[str, float] = {}
    reused = 0

    def synthesis_update(event: SpeechProgress) -> None:
        nonlocal reused
        reused = event.reused
        report_event(on_event, replace(event, elapsed_seconds=time.monotonic() - started))

    def emit(stage: str, audio_ms: int) -> None:
        if on_event is not None:
            report_event(
                on_event,
                SpeechProgress(
                    stage=stage,
                    chapter=None,
                    chapter_index=None,
                    chapter_count=len(script.chapters),
                    completed_chars=script.char_count,
                    total_chars=script.char_count,
                    audio_ms=audio_ms,
                    elapsed_seconds=time.monotonic() - started,
                    reused=reused,
                ),
            )

    try:
        segments = await synthesize_script(
            script,
            engine=resolved,
            voice=voice,
            speed=speed,
            chunks_dir=chunks_dir,
            resume=resume_dir is not None,
            max_retries=max_retries,
            retry_backoff=retry_backoff,
            on_progress=on_progress,
            on_event=synthesis_update,
            control=control,
            cache_dir=cache_dir,
            require_metadata=transcript,
        )
        utterances = script.utterances()
        expected = len(utterances)
        if len(segments) != expected:
            raise AssemblyError(
                f"Expected {expected} audio chunk(s) but got {len(segments)}; "
                "refusing to build a file that is missing content."
            )

        tempo = None if resolved.supports_speed else speed
        # Segment durations are measured before any atempo, so scale them into the
        # output's timeline. Without this a 1.5x Gemini book had chapter marks that
        # drifted 50% late.
        factor = 1.0 / tempo if tempo else 1.0
        segment_spans = _apply_pauses(utterances, segments, factor)
        marks = [m.scaled(factor) for m in _chapter_marks(script, segments)]
        audio_ms = marks[-1].end_ms if marks else 0
        stage_seconds["synthesis"] = time.monotonic() - started

        # Publish only after the stages finish. Staging on the destination
        # filesystem lets us replace an existing output atomically.
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".echo-render-", dir=out_path.parent) as staging:
            staged_audio = Path(staging) / out_path.name
            emit("assembly", audio_ms)
            if control is not None:
                await control.checkpoint()
            phase_started = time.monotonic()
            await asyncio.to_thread(
                asm.assemble,
                [s.path for s in segments],
                staged_audio,
                fmt=fmt,
                chapters=marks,
                title=title,
                author=author,
                speed=tempo,
                bitrate=bitrate,
                scratch_dir=scratch,
                segment_spans_ms=segment_spans,
            )
            stage_seconds["assembly"] = time.monotonic() - phase_started
            emit("metadata", audio_ms)
            if control is not None:
                await control.checkpoint()
            phase_started = time.monotonic()
            staged_srt = None
            if transcript:
                if all(s.timings for s in segments):
                    staged_srt = await asyncio.to_thread(asm.write_srt, staged_audio, _timings(segments, factor))
                elif any(s.timings for s in segments):
                    log.warning("Some chunks have no word timings; no partial transcript written")
                else:
                    log.info(f"{resolved.label} does not report word timings; no transcript written")

            await asyncio.to_thread(add_meta_fields, staged_audio, image_path=cover, title=title, author=author)
            if control is not None:
                await control.checkpoint()
            srt = staged_srt.replace(out_path.with_suffix(".srt")) if staged_srt else None
            staged_audio.replace(out_path)
            stage_seconds["metadata"] = time.monotonic() - phase_started
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    # Only after success: resume chunks surviving a failure is the point of them.
    if resume_dir is not None:
        clean_resume(segments, chunks_dir)
    emit("done", audio_ms)
    return SpeechResult(
        path=out_path,
        chapters=marks,
        duration_ms=audio_ms,
        transcript=srt,
        engine=resolved.name,
        voice=voice,
        segments=len(segments),
        stage_seconds=stage_seconds,
        reused=reused,
    )


def _apply_pauses(utterances: list[Utterance], segments: list[Segment], factor: float) -> list[int | None] | None:
    """Extend segment spans with any extra silence needed before the next chunk."""
    if not any(u.pause_after_ms for u in utterances[:-1]):
        return None
    spans: list[int | None] = [None] * len(segments)
    for i, utterance in enumerate(utterances[:-1]):
        if utterance.pause_after_ms <= 0:
            continue
        segment = segments[i]
        target_ms = round(utterance.pause_after_ms / factor)
        missing_ms = target_ms - asm.trailing_silence_ms(segment.path, target_ms)
        if missing_ms > 0:
            segment.duration_ms += missing_ms
            spans[i] = segment.duration_ms
    return spans


def _chapter_marks(script: Script, segments: list[Segment]) -> list[ChapterMark]:
    durations: list[list[int]] = [[] for _ in script.chapters]
    offset = 0
    for index, chapter in enumerate(script.chapters):
        end = offset + len(chapter.utterances)
        durations[index].extend(segment.duration_ms for segment in segments[offset:end])
        offset = end
    return asm.chapter_marks([c.title for c in script.chapters], durations)


def _timings(segments: list[Segment], factor: float) -> list[tuple[int, list]]:
    if factor == 1.0:
        return [(s.duration_ms, s.timings) for s in segments]
    from echo.script import Timing  # noqa: PLC0415

    return [
        (
            round(s.duration_ms * factor),
            [Timing(round(t.start_ms * factor), round(t.end_ms * factor), t.text) for t in s.timings],
        )
        for s in segments
    ]


async def aspeak_chapters(
    chapters: list[Chapter],
    out_path: str | Path,
    *,
    engine: str | SpeechEngine = None,
    chunk_size: int = None,
    title: str = None,
    **options,
) -> SpeechResult:
    """Async form of :func:`speak_chapters`, for callers already in an event loop."""
    resolved = _resolve_engine(engine)
    limit = min(chunk_size or defaults.CHUNK_SIZE, resolved.max_chars)
    script = script_from_chapters(chapters, limit, title=title, author=options.get("author"))
    return await aspeak_script(script, out_path, engine=resolved, title=title, **options)


def speak_chapters(
    chapters: list[Chapter],
    out_path: str | Path,
    *,
    engine: str | SpeechEngine = None,
    voice: str = None,
    speed: float = None,
    fmt: str = None,
    title: str = None,
    author: str = None,
    cover: str | Path = None,
    bitrate: str = None,
    chunk_size: int = None,
    work_dir: str | Path = None,
    resume_dir: str | Path = None,
    transcript: bool = False,
    max_retries: int = None,
    retry_backoff: float = None,
    on_progress: ProgressCallback = None,
    on_event: SpeechEventCallback | None = None,
    control: SpeechControl | None = None,
    cache_dir: str | Path | None = None,
) -> SpeechResult:
    """Speak titled chapters of plain text into one chaptered audio file.

    Args:
        chapters: ``Chapter(title, text)`` in reading order. Each becomes one
            chapter mark; its text is split to the engine's limit on its own.
        out_path: destination. The format comes from its suffix (``.mp3`` or
            ``.m4b``) unless ``fmt`` is given. MP3 carries ID3 CHAP/CTOC chapter
            frames; M4B carries native chapters.
        engine: a registry name (default ``kokoro``; also ``qwen``, ``edge``,
            ``mlx``)
            or a :class:`~echo.audio.engines.SpeechEngine` instance.
        voice: engine-specific voice id; the engine's default when omitted.
        speed: rate multiplier. Applied by the engine when it can, else by ffmpeg.
        title, author, cover: written as tags (and cover art).
        bitrate: used whenever audio is re-encoded (default ``64k``).
        chunk_size: upper bound on utterance length, before the engine's own limit.
        work_dir: parent for scratch files; a private subdirectory is made inside
            it and removed when the call returns or raises. System temp by default.
        resume_dir: opt-in. Chunks are kept here, reused by a later call with the
            same text, voice, engine and speed, and removed after success.
        transcript: also write an ``.srt`` beside the output, when the engine
            reports timings.
        max_retries, retry_backoff: per-utterance retry policy.
        on_progress: ``on_progress(done, total)`` in utterances.
        on_event: structured synthesis, assembly and completion progress.
        control: caller-managed pause, resume and cancellation.
        cache_dir: opt-in persistent audio and timing cache across conversions.

    Returns:
        :class:`SpeechResult` with the path and each chapter's start and end.

    Raises:
        EngineUnavailable: before any synthesis, with what to install or set.
        SynthesisError: an utterance still failed after its retries.
        AssemblyError: ffmpeg could not build the file.

    Blocking; from inside an event loop, await :func:`aspeak_chapters` instead.
    """
    return asyncio.run(
        aspeak_chapters(
            chapters,
            out_path,
            engine=engine,
            voice=voice,
            speed=speed,
            fmt=fmt,
            title=title,
            author=author,
            cover=cover,
            bitrate=bitrate,
            chunk_size=chunk_size,
            work_dir=work_dir,
            resume_dir=resume_dir,
            transcript=transcript,
            max_retries=max_retries,
            retry_backoff=retry_backoff,
            on_progress=on_progress,
            on_event=on_event,
            control=control,
            cache_dir=cache_dir,
        )
    )


def speak_script(script: Script, out_path: str | Path, **options) -> SpeechResult:
    """Blocking form of :func:`aspeak_script`."""
    return asyncio.run(aspeak_script(script, out_path, **options))
