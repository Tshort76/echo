"""The app's pipeline: a file on disk in, an audiobook out.

Everything about *speaking* is the ``echo`` library's; this module adds what
only the app needs — extraction, normalization, and the ``.env`` defaults,
which it passes to the library as arguments.

    extract  ->  Document        what the file says
    normalize->  Script          what the narrator says, in chapters
    synthesize-> Segment[]       one audio file per utterance
    assemble ->  .m4b / .mp3     one file, with chapter marks
    tag      ->  metadata + cover art
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import echo.audio.assemble as asm
import echo.audio.tts as tts
import echo_app.constants as ec
import echo_app.normalize as norm
from echo.audio.engines import SpeechEngine
from echo.audio.engines import get_engine as _library_get_engine
from echo.speech import SpeechResult, speak_script
from echo_app.narration import (
    PRESETS, PreparedChapter, PreparedDocument, apply_lexicon, chapter_numbers, global_lexicon_path,
    load_lexicon, preset_speed,
)
from echo_app.document import Document, Script
from echo_app.extractors import extract

log = logging.getLogger(__name__)


def get_engine(name: str = None) -> SpeechEngine:
    """The library's registry, defaulting to ``DEFAULT_ENGINE`` from ``.env``."""
    return _library_get_engine(name or ec.DEFAULT_ENGINE)


def default_voice(engine: SpeechEngine) -> str:
    """``DEFAULT_VOICE`` from ``.env`` names an edge voice; other engines keep their own."""
    return ec.DEFAULT_VOICE if engine.name == "edge" else engine.default_voice()


# ─────────────────────────────────────────────────────────────────────────────
# Introspection helpers
# ─────────────────────────────────────────────────────────────────────────────


def print_voices(engine: str = None) -> None:
    for voice in get_engine(engine).voices():
        print(f"{voice.id}\t{voice.label}\t{voice.tags}")


def open_in_default_app(path: Path) -> None:
    """Open a file with the OS default application.

    ``os.startfile`` exists only on Windows, so the previous version of this
    raised AttributeError on macOS and Linux.
    """
    path = str(Path(path).resolve())
    if sys.platform == "darwin":
        subprocess.run(["open", path], check=False)
    elif os.name == "nt":
        os.startfile(path)  # noqa: S606 — Windows-only branch
    else:
        subprocess.run(["xdg-open", path], check=False)


PREVIEW_TEXT = (
    "This is a short sample of this voice, at the speed you chose. "
    "If you like how it sounds, it will read your whole book this way."
)


def preview_path(voice: str, engine: str = None, output_dir: Path = None) -> Path:
    """Where a preview of ``voice`` is written.

    Deterministic, and stable across runs: the filename is a slug of the engine and
    voice. It used to be ``abs(hash(voice))``, but Python randomizes string hashing
    per process, so every launch wrote a new file and nothing was ever reused.

    Defaults to a temp directory rather than the output folder or the cwd — a preview
    is scratch, and the previous default dropped ``sample.mp3`` wherever you ran it.
    """
    resolved = get_engine(engine)
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", voice).strip("-") or "voice"
    directory = Path(output_dir) if output_dir else Path(tempfile.gettempdir()) / "echo-preview"
    return directory / f"{resolved.name}-{slug}{resolved.audio_suffix}"


def preview_voice(
    voice: str,
    speed: float = 1.0,
    engine: str = None,
    output_dir: Path = None,
    text: str = None,
    open_after: bool = True,
) -> Path:
    """Synthesize a short sample of ``voice`` and open it, to audition it.

    The one preview implementation. There were three — this, a copy in the GUI worker
    and a dead edge-only helper — each with different sample text and a different
    destination.

    ``speed`` is honoured even on engines that cannot vary their own rate: ffmpeg
    applies it, exactly as the assembler does for a real book. Otherwise a preview of
    a Gemini voice would play at 1.0x while claiming to be at the chosen speed.
    """
    resolved = get_engine(engine)
    resolved.check_available()  # fail with "set GEMINI_API_KEY", not a stack trace

    out = preview_path(voice, engine, output_dir)
    out.parent.mkdir(parents=True, exist_ok=True)
    # Always re-synthesized: a stable name keeps one file per voice rather than
    # skipping work, so a preview always reflects the current text and speed.
    out.unlink(missing_ok=True)

    needs_ffmpeg = not resolved.supports_speed and abs(speed - 1.0) > 0.001
    # Stage the engine's own output separately when ffmpeg has to re-encode it. For an
    # engine that already emits .mp3, the final path *is* out.with_suffix(".mp3"), so
    # passing `out` as both input and output had ffmpeg truncating the file it was
    # reading — which produced a preview about 30% too short rather than an error.
    raw = out.with_name(f"{out.stem}.raw{resolved.audio_suffix}") if needs_ffmpeg else out

    asyncio.run(resolved.synthesize(text or PREVIEW_TEXT, voice, speed if not needs_ffmpeg else 1.0, raw))

    if needs_ffmpeg:
        log.info(f"{resolved.label} cannot vary its rate; applying {speed}x with ffmpeg")
        out = asm.assemble([raw], out.with_suffix(".mp3"), fmt="mp3", speed=speed)
        raw.unlink(missing_ok=True)

    if open_after:
        open_in_default_app(out)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Pipeline stages
# ─────────────────────────────────────────────────────────────────────────────


def extract_document(input_path: str | Path, configs: dict = None) -> Document:
    """Parse a file into a structured Document and apply the rules normalizer."""
    doc = extract(input_path, **(configs or {}))
    return norm.apply_rules(doc)


def convert_to_text(input_path: str | Path, configs: dict = None) -> str:
    """Extract a file's narratable text as a plain string.

    Retained for callers that only want text — the pipeline itself now passes a
    :class:`~echo_app.document.Document` so it can carry chapters and skip lists.
    """
    return extract_document(input_path, configs).as_text()


def build_script(
    doc: Document,
    engine_name: str = None,
    normalizer: str = None,
    chunk_size: int = None,
) -> Script:
    """Turn a Document into a chapter-aware Script sized for the engine."""
    engine = get_engine(engine_name)
    limit = min(chunk_size or ec.CHUNK_SIZE, engine.max_chars)
    resolved = norm.get_normalizer(normalizer)
    # Fail before any synthesis rather than falling back for every chunk: if LLM
    # normalization was asked for, silently not doing it is the wrong answer.
    resolved.check_available()
    return norm.build_script(doc, chunk_size=limit, normalizer=resolved)


# ─────────────────────────────────────────────────────────────────────────────
# The whole pipeline
# ─────────────────────────────────────────────────────────────────────────────


def validate_voice(engine: str = None, voice: str = None) -> str:
    resolved = get_engine(engine)
    resolved.check_available()
    voice = voice or default_voice(resolved)
    if check := getattr(resolved, "check_voice", None):
        check(voice)
    if resolved.name == "edge" and not re.fullmatch(r"[\w-]+-[\w-]+-\w+Neural", voice):
        raise ValueError(f"Invalid Edge voice {voice!r}. See --list-voices -e edge.")
    return voice


def prepare_document(
    file_path, engine=None, normalizer=None, parser_configs=None, preset="natural", lexicon=None, chapters=None,
) -> PreparedDocument:
    """Prepare editable narration without loading a speech model or generating audio."""
    started = time.perf_counter()
    preset_speed(preset)
    mapping = load_lexicon(lexicon)
    source = Path(file_path).expanduser().absolute()
    limit = min(get_engine(engine).max_chars, ec.CHUNK_SIZE)
    doc = norm.apply_rules(extract(source, **(parser_configs or {})), technical=preset == "technical")
    pauses = preset in ("audiobook", "study")
    script = norm.build_script(doc, chunk_size=limit, preserve_paragraphs=pauses)
    numbers = chapter_numbers(chapters, len(script.chapters))
    cleaner = norm.get_normalizer(normalizer)
    cleaner.check_available()
    book = PreparedDocument(str(source), [], doc.title, doc.author, list(doc.provenance.get("warnings", [])),
                            dict(doc.provenance), preset)
    originals = []
    for number in numbers:
        chapter = script.chapters[number - 1]
        # Restrict remote normalization to selected chapters. Keep the deterministic text for review.
        parts, headings = [], []
        for utterance in chapter.utterances:
            separator = "\n\n" if not pauses or utterance.pause_after_ms else " "
            originals.append(utterance.text + separator)
            text = apply_lexicon(cleaner.normalize(utterance.text), mapping)
            if utterance.pause_after_ms == 800:
                headings.append(text)
            parts.append(text + separator)
        book.chapters.append(PreparedChapter(chapter.title, "".join(parts).strip(), headings))
    if cleaner.name != "off" or mapping:
        book.original_text = "".join(originals).strip()
    if rejected := getattr(cleaner, "rejected", 0):
        book.warnings.append(f"Kept original text for {rejected} rejected normalization request(s).")
    book.provenance["chapter_numbers"] = numbers
    book.preparation_seconds = time.perf_counter() - started
    return book


def check_destination(source: Path, target: Path) -> None:
    """Protect the input even when an output is an existing hard link or symlink."""
    if source.resolve() == target.resolve() or (target.exists() and source.exists() and target.samefile(source)):
        raise ValueError(f"Refusing to overwrite the source document: {target}. Choose another output.")


def save_narration(book: PreparedDocument, path: str | Path = None) -> Path:
    source = Path(book.source_path)
    target = Path(path).expanduser() if path else source.with_suffix(".narration.txt")
    check_destination(source, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as staging:
        staged = Path(staging) / target.name
        staged.write_text(book.as_text(), encoding="utf-8")
        staged.replace(target)
    return target


@dataclass(slots=True)
class ConversionResult:
    speech: SpeechResult
    text_path: Path | None
    warnings: list[str]
    stage_seconds: dict[str, float]

    @property
    def path(self) -> Path:
        return self.speech.path


def render_audiobook(
    prepared: PreparedDocument, output_path=None, *, mp3_meta=None, voice=None, speed=None, engine=None,
    fmt=None, write_text_file=False, write_transcript=None, resume=True, cache_dir=None, control=None, on_event=None,
) -> ConversionResult:
    """Render the reviewed text exactly once, without repeating extraction or normalization."""
    source = Path(prepared.source_path)
    resolved_engine = get_engine(engine)
    voice = validate_voice(engine, voice)
    speed = preset_speed(prepared.preset) if speed is None else speed
    if not 0.5 <= speed <= 3:
        raise ValueError("Speed must be between 0.5 and 3.")
    fmt = (fmt or ec.DEFAULT_FORMAT).lower().lstrip(".")
    if fmt not in asm.FORMATS:
        raise ValueError(f"Unsupported audio format: {fmt}")
    base = Path(ec.OUTPUT_FOLDER) / source.name if ec.OUTPUT_FOLDER else source
    output_path = Path(output_path or base).expanduser().with_suffix(f".{fmt}")
    check_destination(source, output_path)
    write_transcript = ec.WRITE_TRANSCRIPT if write_transcript is None else write_transcript
    if write_transcript:
        check_destination(source, output_path.with_suffix(".srt"))
    script = prepared.to_script(min(ec.CHUNK_SIZE, resolved_engine.max_chars))
    for warning in prepared.warnings:
        log.warning("%s", warning)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    text_path = save_narration(prepared, output_path.with_suffix(".narration.txt")) if write_text_file else None
    mp3_meta = dict(mp3_meta or {})
    result = speak_script(
        script,
        output_path,
        engine=resolved_engine,
        on_event=on_event,
        control=control,
        cache_dir=cache_dir,
        voice=voice,
        speed=speed,
        fmt=fmt,
        title=mp3_meta.get("title") or script.title,
        author=mp3_meta.get("author") or script.author,
        cover=mp3_meta.get("image_path"),
        bitrate=ec.M4B_BITRATE,
        # The app resumes interrupted books from a folder beside the output.
        resume_dir=tts.chunks_dir_for(output_path) if resume else None,
        transcript=write_transcript,
        max_retries=ec.MAX_RETRIES,
        retry_backoff=ec.RETRY_BACKOFF_SECONDS,
    )
    warnings = list(prepared.warnings)
    if write_transcript and result.transcript is None:
        warnings.append("No complete transcript available for this narration.")
        log.warning("%s", warnings[-1])
    return ConversionResult(result, text_path, warnings, {"preparation": prepared.preparation_seconds, **result.stage_seconds})


def file_to_audio(
    file_path: str | Path,
    output_path: str | Path = None,
    mp3_meta: dict = None,
    voice: str = None,
    speed: float = None,
    engine: str = None,
    fmt: str = None,
    normalizer: str = None,
    write_text_file: bool = False,
    write_transcript: bool = None,
    parser_configs: dict = None,
    resume: bool = True,
    *,
    prepared: PreparedDocument = None,
    preset: str = "natural",
    lexicon=None,
    chapters=None,
    cache_dir=None,
    control=None,
    on_event=None,
) -> Path:
    """Convert a text-bearing file into an audiobook.

    Args:
        file_path: source ``.pdf``, ``.epub``, ``.txt`` or ``.md``.
        output_path: destination; the suffix follows ``fmt`` when given.
        mp3_meta: ``title`` / ``author`` / ``image_path`` for tagging.
        voice: engine-specific voice id; the engine's default when omitted.
        speed: playback multiplier, applied by the engine or by ffmpeg.
        engine: ``kokoro`` (default), ``qwen``, ``edge`` or ``mlx``.
        fmt: ``m4b`` (default, chaptered) or ``mp3``.
        normalizer: ``off`` (default), ``local`` or ``gemini``.
        write_text_file: also write the narrated text beside the audio.
        write_transcript: also write an ``.srt`` when the engine reports timings.
        parser_configs: extractor options (``first_page``, ``last_page``,
            ``force_ocr``, ``use_docling``).
        resume: reuse chunks left behind by an interrupted run.

    Returns:
        Path to the finished audio file.
    """
    if prepared is None:
        voice = validate_voice(engine, voice)
        prepared = prepare_document(file_path, engine, normalizer, parser_configs, preset, lexicon, chapters)
    elif Path(file_path).expanduser().resolve() != Path(prepared.source_path).resolve():
        raise ValueError("Reviewed narration belongs to a different source.")
    return render_audiobook(
        prepared, output_path, mp3_meta=mp3_meta, voice=voice, speed=speed, engine=engine, fmt=fmt,
        write_text_file=write_text_file, write_transcript=write_transcript, resume=resume, cache_dir=cache_dir,
        control=control, on_event=on_event,
    ).path


def file_to_mp3(
    file_path: str | Path,
    mp3_path: str | Path = None,
    mp3_meta: dict = None,
    voice: str = None,
    speed: float = None,
    write_text_file: bool = False,
    parser_configs: dict = None,
    **kwargs,
) -> Path:
    """Backwards-compatible wrapper: same arguments as before, MP3 output."""
    return file_to_audio(
        file_path,
        output_path=mp3_path,
        mp3_meta=mp3_meta,
        voice=voice,
        speed=speed,
        fmt=kwargs.pop("fmt", "mp3"),
        write_text_file=write_text_file,
        parser_configs=parser_configs,
        **kwargs,
    )


def text_to_mp3(text: str, mp3_path: str | Path, voice: str = None, speed: float = None, engine: str = None) -> Path:
    """Convert a string straight to audio, detecting plain-text headings as chapters."""
    from echo_app.extractors.text import blocks_from_plain_text  # noqa: PLC0415

    resolved = get_engine(engine)
    script = build_script(Document(blocks=blocks_from_plain_text(text)), engine_name=resolved.name)
    output_path = Path(mp3_path)
    return speak_script(
        script,
        output_path,
        engine=resolved,
        voice=voice or default_voice(resolved),
        speed=ec.DEFAULT_SPEED if speed is None else speed,
        fmt=output_path.suffix.lstrip(".") or "mp3",
        bitrate=ec.M4B_BITRATE,
        max_retries=ec.MAX_RETRIES,
        retry_backoff=ec.RETRY_BACKOFF_SECONDS,
    ).path
