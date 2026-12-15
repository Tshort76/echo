"""Drive a :class:`~echo.script.Script` through a speech engine.

What changed here, beyond becoming engine-agnostic:

* **Retry.** Every engine fails transiently — edge-tts's unofficial endpoint
  returns websocket 403s, cloud engines rate-limit. Each utterance gets several
  attempts with backoff.
* **Resume.** Chunk files are named by position *and* by a digest of what they
  say (engine, voice, speed, text), and kept until assembly succeeds, so a
  re-run skips everything already on disk — and a chunk directory reused for
  different text can never splice the old audio into the new file.
* **No partial success.** ``asyncio.gather`` used to run without
  ``return_exceptions``, so one failure anywhere aborted the run; now every
  utterance is attempted and the summary names what failed, rather than a
  half-finished book being silently assembled.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import tempfile
import time
from pathlib import Path
from typing import Callable

from echo import defaults
from echo.audio.chunk_cache import ChunkCache, audio_key, metadata_path, read_segment, write_metadata
from echo.audio.engines import EngineUnavailable, SpeechEngine, get_engine
from echo.errors import SynthesisCancelled, SynthesisError
from echo.progress import SpeechControl, SpeechEventCallback, SpeechProgress, report_event
from echo.script import Script, Segment, Utterance

log = logging.getLogger(__name__)

#: ``on_progress(done, total)``, in utterances. Called from the event loop thread.
ProgressCallback = Callable[[int, int], None]


def chunks_dir_for(output_path: Path) -> Path:
    """The app's resume directory convention: ``<name>_chunks`` beside the output."""
    output_path = Path(output_path)
    return output_path.parent / f"{output_path.stem}_chunks"


def _segment_path(chunks_dir: Path, index: int, engine: SpeechEngine, voice: str, speed: float, text: str) -> Path:
    identity = getattr(engine, "cache_identity", engine.name)
    key = "\x1f".join((identity, voice, f"{speed:.4f}", text))
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
    return chunks_dir / f"chunk_{digest}_{index:05d}{engine.audio_suffix}"


def _report(on_progress: ProgressCallback | None, done: int, total: int) -> None:
    """A broken progress callback must not fail the utterance it reports on."""
    if on_progress is None:
        return
    try:
        on_progress(done, total)
    except Exception:
        log.exception("on_progress callback raised; ignoring")


def _usable(path: Path) -> int:
    """Duration of an existing chunk in ms, or 0 if it isn't usable."""
    from echo.audio.assemble import audio_duration_ms  # noqa: PLC0415 (avoids a cycle)

    try:
        if not path.exists() or path.stat().st_size == 0:
            return 0
        return audio_duration_ms(path)
    except Exception:
        return 0


async def _synthesize_one(
    engine: SpeechEngine,
    index: int,
    utterance: Utterance,
    voice: str,
    speed: float,
    path: Path,
    attempts: int,
    backoff: float,
    control: SpeechControl | None,
) -> Segment:
    last_error: Exception | None = None
    with tempfile.TemporaryDirectory(prefix=".synthesize-", dir=path.parent) as directory:
        staged = Path(directory) / path.name
        for attempt in range(1, attempts + 1):
            if control is not None:
                await control.checkpoint()
            try:
                result = await engine.synthesize(utterance.text, utterance.voice or voice, speed, staged)
                duration = result.duration_ms or _usable(staged)
                if duration <= 0 or not staged.stat().st_size:
                    raise EngineUnavailable(f"chunk {index} was written but contains no audio")
                segment = Segment(index=index, path=staged, duration_ms=duration, timings=result.timings)
                write_metadata(segment)
                metadata_path(staged).replace(metadata_path(path))
                staged.replace(path)
                segment.path = path
                return segment
            except Exception as ex:
                last_error = ex
                staged.unlink(missing_ok=True)
                if attempt == attempts:
                    break
                delay = backoff * (2 ** (attempt - 1))
                log.warning(
                    f"Chunk {index} failed on attempt {attempt}/{attempts} "
                    f"({type(ex).__name__}: {str(ex)[:120]}); retrying in {delay:.1f}s"
                )
                if control is not None:
                    # A cancellation during network backoff need not wait out the retry.
                    ends_at = time.monotonic() + delay
                    while time.monotonic() < ends_at:
                        await control.checkpoint()
                        await asyncio.sleep(max(0.0, min(0.1, ends_at - time.monotonic())))
                else:
                    await asyncio.sleep(delay)

    raise SynthesisError(f"chunk {index} failed after {attempts} attempts: {last_error}") from last_error


async def synthesize_script(
    script: Script,
    engine: SpeechEngine = None,
    voice: str = None,
    speed: float = None,
    chunks_dir: Path = None,
    resume: bool = True,
    max_retries: int = None,
    retry_backoff: float = None,
    on_progress: ProgressCallback = None,
    on_event: SpeechEventCallback | None = None,
    control: SpeechControl | None = None,
    cache_dir: Path | None = None,
    require_metadata: bool = False,
) -> list[Segment]:
    """Synthesize every utterance in ``script``, returning segments in order.

    ``on_progress(done, total)`` is called once up front and after each utterance.
    """
    started = time.monotonic()
    if control is not None:
        await control.checkpoint()
    engine = engine or get_engine()
    engine.check_available()
    voice = voice or engine.default_voice()
    # Optional on the protocol, so a caller's own SpeechEngine need not define it.
    check_voice = getattr(engine, "check_voice", None)
    if check_voice:
        for v in {voice} | {u.voice for u in script.utterances() if u.voice}:
            check_voice(v)
    speed = defaults.SPEED if speed is None else speed
    if not math.isfinite(speed) or speed <= 0:
        raise ValueError("Speech speed must be a finite positive number")
    engine_speed = speed if engine.supports_speed else 1.0
    max_retries = defaults.MAX_RETRIES if max_retries is None else max(1, max_retries)
    retry_backoff = defaults.RETRY_BACKOFF_SECONDS if retry_backoff is None else retry_backoff

    chunks_dir = Path(chunks_dir)
    chunks_dir.mkdir(parents=True, exist_ok=True)

    utterances = script.utterances()
    total_chars = max(1, script.char_count)
    segments: list[Segment | None] = [None] * len(utterances)
    paths = [
        _segment_path(chunks_dir, i, engine, u.voice or voice, engine_speed, u.text) for i, u in enumerate(utterances)
    ]
    cache = ChunkCache(Path(cache_dir)) if cache_dir is not None else None
    identity = getattr(engine, "cache_identity", engine.name)
    keys = [audio_key(identity, u.voice or voice, engine_speed, u.text) for u in utterances] if cache else []

    reused = 0
    todo: list[int] = []
    done_chars = 0
    raw_audio_ms = 0
    for i, path in enumerate(paths):
        if control is not None:
            await control.checkpoint()
        segment = read_segment(path, i, allow_legacy=not require_metadata) if resume else None
        if segment is None and cache is not None:
            segment = cache.get(keys[i], path, i)
        if segment is not None:
            segments[i] = segment
            done_chars += len(utterances[i])
            raw_audio_ms += segment.duration_ms
            reused += 1
        else:
            todo.append(i)

    if reused:
        log.info(f"Reusing {reused} of {len(utterances)} previously synthesized chunk(s)")
    done = reused
    reused_chars = done_chars
    chapter_indexes = [i for i, chapter in enumerate(script.chapters) for _ in chapter.utterances]
    first_pending = iter(todo)
    next_pending = next(first_pending, None)
    rendered_started = time.monotonic()

    def emit(index: int | None) -> None:
        if on_event is None:
            return
        chapter_index = chapter_indexes[index] if index is not None else None
        remaining = total_chars - done_chars
        rendered_chars = done_chars - reused_chars
        elapsed = time.monotonic() - rendered_started
        eta = (elapsed * remaining / rendered_chars) if rendered_chars and remaining else None
        report_event(
            on_event,
            SpeechProgress(
                stage="synthesis",
                chapter=script.chapters[chapter_index].title if chapter_index is not None else None,
                chapter_index=chapter_index + 1 if chapter_index is not None else None,
                chapter_count=len(script.chapters),
                completed_chars=done_chars,
                total_chars=total_chars,
                audio_ms=round(raw_audio_ms * engine_speed / speed),
                elapsed_seconds=time.monotonic() - started,
                eta_seconds=eta,
                reused=reused,
            ),
        )

    _report(on_progress, done, len(utterances))
    emit(next_pending)
    if not todo:
        log.info("Progress Report: 100%")
        return [s for s in segments if s is not None]

    log.info(
        f"Synthesizing {len(todo)} chunk(s) with {engine.label}, voice '{voice}', "
        f"speed {speed}x, up to {engine.max_concurrency} at a time"
    )
    if not engine.supports_speed and abs(speed - 1.0) > 0.001:
        log.info(f"{engine.label} has no rate control; {speed}x will be applied when the audio is joined")

    semaphore = asyncio.Semaphore(max(1, engine.max_concurrency))

    async def worker(index: int) -> Segment:
        nonlocal done_chars, done, raw_audio_ms, next_pending
        async with semaphore:
            segment = await _synthesize_one(
                engine,
                index,
                utterances[index],
                voice,
                engine_speed,
                paths[index],
                max_retries,
                retry_backoff,
                control,
            )
            if cache is not None:
                cache.put(keys[index], segment)
            segments[index] = segment
            done_chars += len(utterances[index])
            raw_audio_ms += segment.duration_ms
            done += 1
            log.info(f"Progress Report: {done_chars / total_chars:.0%}")
            _report(on_progress, done, len(utterances))
            # Report the earliest unfinished chunk. Parallel engines may
            # finish a chapter before an earlier one has caught up.
            while next_pending is not None and segments[next_pending] is not None:
                next_pending = next(first_pending, None)
            emit(next_pending if next_pending is not None else index)
        return segment

    results = await asyncio.gather(*(worker(i) for i in todo), return_exceptions=True)
    if (control is not None and control.cancelled) or any(isinstance(r, SynthesisCancelled) for r in results):
        raise SynthesisCancelled("Conversion cancelled.")

    failures: list[str] = []
    for index, result in zip(todo, results, strict=True):
        if isinstance(result, BaseException):
            failures.append(f"chunk {index}: {result}")
        else:
            segments[result.index] = result

    if failures:
        raise SynthesisError(
            f"{len(failures)} of {len(utterances)} chunk(s) could not be synthesized. "
            + (f"Completed chunks are kept in {chunks_dir}, so re-running resumes from there." if resume else "")
            + "\n  "
            + "\n  ".join(failures[:10])
        )

    return [s for s in segments if s is not None]
