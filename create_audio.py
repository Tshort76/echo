import argparse
import json
import logging
import sys
from contextlib import nullcontext, redirect_stdout
from dataclasses import asdict
from pathlib import Path

from echo.text import split_text

import echo_app.constants as ec
import echo_app.core as core
import echo_app.gutenberg as gutenberg
from echo.audio.assemble import FORMATS
from echo.audio.mp3_utils import configure_ffmpeg
from echo.audio.engines import available_engines, engine_names
from echo_app.extractors import SUPPORTED_SUFFIXES
from echo_app.normalize import NORMALIZER_NAMES
from echo_app.research import AGENTS, ResearchError, research

log = logging.getLogger(__name__)


def _coerce_playback_speed(arg: str) -> float:
    try:
        rate = float(arg)
    except ValueError:
        raise argparse.ArgumentTypeError(f"Invalid value: '{arg}' is not a valid number.")
    if not 0.5 <= rate <= 3:
        raise argparse.ArgumentTypeError(f"Invalid value: '{arg}' must be between 0.5 and 3")
    return rate


def _json_type(s: str) -> dict:
    """Parse a JSON object, tolerating shell-friendly quoting.

    Strict JSON is tried first; only if that fails do we apply the lenient
    single-quote rewrite (handy from PowerShell, where escaping double quotes is
    painful). The old version rewrote unconditionally, which meant correct JSON
    was rejected.
    """
    try:
        value = json.loads(s)
    except json.JSONDecodeError:
        try:
            lenient = s.replace('"', "").replace("'", '"').replace("\\\\", "/")
            value = json.loads(lenient)
        except json.JSONDecodeError as e:
            raise argparse.ArgumentTypeError(f"Invalid JSON string: {e}")
    if not isinstance(value, dict):
        raise argparse.ArgumentTypeError("--meta must be a JSON object, e.g. '{\"title\": \"A Book\"}'")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=f"Generate audiobooks from {', '.join(SUPPORTED_SUFFIXES)} files",
    )
    parser.add_argument("file_path", nargs="?", help="Path to the source document.")
    parser.add_argument("-o", "--output", dest="output", default=None, help="Path for the audio file.")

    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--inspect", action="store_true", help="Show chapters, duration estimate and extraction warnings.")
    modes.add_argument("--preview", action="store_true", help="Audition a voice using the document opening or a sample.")
    modes.add_argument("--text-only", action="store_true", help="Export narration without synthesizing audio.")
    modes.add_argument("--doctor", action="store_true", help="Show runtime, ffmpeg, engine and model diagnostics.")
    parser.add_argument("--chapters", help="One-based chapter numbers or ranges, e.g. 1,3-7.")
    parser.add_argument("--lexicon", help="Book pronunciation overrides in JSON or YAML.")
    parser.add_argument("--preset", choices=core.PRESETS, default="natural", help="Narration style.")
    parser.add_argument("--cache-dir", type=Path, help="Keep reusable speech chunks across successful conversions.")
    parser.add_argument("--json", action="store_true", help="Emit a JSON result on stdout. Preview writes without opening.")
    gutenberg = parser.add_argument_group("Project Gutenberg")
    gutenberg.add_argument(
        "-g",
        "--gutenberg",
        dest="gutenberg",
        metavar="TITLE",
        default=None,
        help="Search Project Gutenberg for this title and convert the best match, instead of a local file.",
    )
    gutenberg.add_argument("--author", default=None, help="Narrow the Gutenberg search to this author.")
    gutenberg.add_argument(
        "--gutenberg-id", type=int, default=None, help="Convert this exact Project Gutenberg book id."
    )
    gutenberg.add_argument(
        "--language", default="en", help="Catalogue language code to search. (Default: en)"
    )
    modes.add_argument(
        "--list-matches",
        action="store_true",
        help="Show what the Gutenberg search finds (with ids) and exit, without converting.",
    )
    gutenberg.add_argument(
        "--prefer",
        choices=("epub", "text"),
        default="epub",
        help="Which Gutenberg edition to download. EPUB keeps chapter structure. (Default: epub)",
    )

    research_group = parser.add_argument_group("Gemini Deep Research")
    research_group.add_argument(
        "-r",
        "--research",
        dest="research",
        metavar="TOPIC",
        default=None,
        help="Research this topic with Gemini Deep Research and narrate the report. Takes 2-15 minutes.",
    )
    research_group.add_argument(
        "--agent",
        choices=tuple(AGENTS),
        default=ec.RESEARCH_AGENT,
        help=f"Deep Research agent depth. (Default: {ec.RESEARCH_AGENT})",
    )
    parser.add_argument(
        "--name",
        default=None,
        help="Name for the run, used for the audio filename and title. Required with --research.",
    )
    parser.add_argument(
        "-e",
        "--engine",
        dest="engine",
        default=ec.DEFAULT_ENGINE,
        help=f"TTS engine: {', '.join(engine_names())}. (Default: {ec.DEFAULT_ENGINE})",
    )
    parser.add_argument(
        "-v",
        "--voice",
        dest="voice",
        default=None,
        help="Voice id for the chosen engine. (Default: the engine's own default)",
    )
    parser.add_argument(
        "-s",
        "--speed",
        dest="speed",
        type=_coerce_playback_speed,
        default=None,
        help=f"Playback speed multiplier. (Default: {ec.DEFAULT_SPEED})",
    )
    parser.add_argument(
        "-f",
        "--format",
        dest="fmt",
        choices=FORMATS,
        default=ec.DEFAULT_FORMAT,
        help=f"Output format. m4b carries chapter marks. (Default: {ec.DEFAULT_FORMAT})",
    )
    parser.add_argument(
        "-n",
        "--normalize",
        dest="normalizer",
        choices=NORMALIZER_NAMES,
        default=ec.NORMALIZER,
        help=f"LLM text normalization for narration. (Default: {ec.NORMALIZER})",
    )
    parser.add_argument(
        "-m",
        "--meta",
        dest="mp3_meta",
        type=_json_type,
        default={},
        help='Metadata, e.g. \'{"title": "A Book", "author": "An Author", "image_path": "cover.jpg"}\'',
    )
    parser.add_argument("--first-page", type=int, default=None, help="First PDF page to read (1-indexed).")
    parser.add_argument("--last-page", type=int, default=None, help="Last PDF page to read (inclusive).")
    parser.add_argument("--force-ocr", action="store_true", help="OCR every PDF page, ignoring its text layer.")
    parser.add_argument("--docling", action="store_true", help="Use Docling for extraction (needs `pip install docling`).")
    parser.add_argument("--save", action="store_true", help="Also write the narrated text to a .txt file.")
    parser.add_argument("--transcript", action="store_true", help="Also write an .srt transcript, if the engine reports timings.")
    parser.add_argument("--no-resume", action="store_true", help="Ignore chunks left by an interrupted run.")
    modes.add_argument("--list-voices", action="store_true", help="List the chosen engine's voices and exit.")
    modes.add_argument("--list-engines", action="store_true", help="Show which engines are ready to use and exit.")
    parser.add_argument("--debug", action="store_true", help="Verbose logging.")
    return parser


def main(argv: list[str] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format=ec.LOG_FORMAT, datefmt=ec.LOG_DATE_FORMAT, stream=sys.stderr)
    args.speed = core.preset_speed(args.preset) if args.speed is None else args.speed
    try:
        # Third-party model loaders sometimes print to stdout.
        with redirect_stdout(sys.stderr) if args.json else nullcontext():
            result = run(args)
    except (OSError, ValueError, RuntimeError, NotImplementedError, gutenberg.GutenbergError, ResearchError) as ex:
        if args.json:
            print(json.dumps({"error": str(ex)}))
        else:
            log.error("%s", ex, exc_info=args.debug)
        return 1
    if args.json:
        print(json.dumps(result, default=str, ensure_ascii=False))
    return 0


def _engines():
    records = []
    for engine, ok, reason in available_engines():
        model = getattr(engine, "model_id", None)
        cached = None
        if model:
            try:
                from huggingface_hub import try_to_load_from_cache
                cached = Path(model).is_dir() or isinstance(try_to_load_from_cache(model, "config.json"), str)
            except (ImportError, ValueError, OSError):
                pass
        records.append(dict(engine=engine.name, label=engine.label, ready=ok, reason=reason,
                            mode="online" if engine.name == "edge" else "local", model=model, config_cached=cached))
    return records


def _progress(event):
    if event.stage == "synthesis" and event.reused:
        log.info("Reused %s chunks · %.0f%% complete", event.reused,
                 100 * event.completed_chars / max(1, event.total_chars))
    elif event.stage == "synthesis" and event.elapsed_seconds and event.completed_chars:
        eta = f"{event.eta_seconds / 60:.1f} min left" if event.eta_seconds is not None else "estimating"
        log.info("Chapter %s/%s · %.0f%% · %.1f× · %s", event.chapter_index, event.chapter_count,
                 100 * event.completed_chars / max(1, event.total_chars),
                 event.audio_ms / 1000 / event.elapsed_seconds, eta)
    elif event.stage != "synthesis":
        log.info("%s", event.stage.capitalize())


def run(args):
    if args.list_engines or args.doctor:
        records = _engines()
        result = {"engines": records}
        if args.doctor:
            result.update(python=sys.version.split()[0], executable=sys.executable, ffmpeg=configure_ffmpeg(),
                          default_engine=ec.DEFAULT_ENGINE)
            if not args.json:
                print(f"Python {result['python']} ({sys.executable})\nffmpeg: {result['ffmpeg'] or 'missing'}")
                print(f"Default engine: {ec.DEFAULT_ENGINE}")
        if not args.json:
            for record in records:
                status = "ready" if record["ready"] else "unavailable — " + record["reason"]
                print(f"{record['engine']:14} {record['label']:38} {record['mode']} · {status}")
                if args.doctor and record["model"]:
                    print(f"  Model: {record['model']} · config cached: {record['config_cached']}")
        return result

    if args.list_voices:
        if not args.json:
            core.print_voices(args.engine)
        return {"voices": [asdict(v) for v in core.get_engine(args.engine).voices()]}

    if args.list_matches:
        if not (args.gutenberg or args.author):
            raise ValueError("--list-matches needs --gutenberg TITLE or --author.")
        matches = gutenberg.search(args.gutenberg or "", args.author, language=args.language)
        if not matches:
            raise ValueError("No matches. Try fewer words, or drop --author.")
        if not args.json:
            print(f"{'id':>7}  {'downloads':>10}  formats            title — author")
            for book in matches:
                formats = ",".join(book.available_formats())
                print(f"{book.id:>7}  {book.download_count:>10,}  {formats:<18} {book.title} — {book.author}")
            print("\nConvert one with:  --gutenberg-id <id>")
        return {"matches": [asdict(book) for book in matches]}

    sources = [args.file_path, args.gutenberg, args.gutenberg_id, args.research]
    if sum(x is not None for x in sources) > 1:
        raise ValueError("Choose one source: a file, Gutenberg title or ID, or research topic.")
    if not any(sources) and not args.preview:
        raise ValueError("Choose a file, --gutenberg TITLE or --research TOPIC. See --help.")
    if args.research and not args.name:
        raise ValueError("--research needs --name; it names the audio file and the title.")
    if args.chapters and not any(sources):
        raise ValueError("--chapters requires a document.")
    if args.lexicon:
        core.load_lexicon(args.lexicon)
    if not args.inspect and not args.text_only:
        args.voice = core.validate_voice(args.engine, args.voice)
        log.info("Engine %s · voice %s · %.2f×", args.engine, args.voice, args.speed)
    if args.research:
        found = research(args.research, args.name, agent=args.agent, keep=args.save, on_progress=log.info)
        args.file_path = str(found.path)
        args.mp3_meta = {**found.as_meta(), **args.mp3_meta}
        if found.notes_path:
            log.info("Kept the cited report at %s", found.notes_path)

    if args.gutenberg or args.gutenberg_id:
        downloaded = gutenberg.fetch(title=args.gutenberg, author=args.author, book_id=args.gutenberg_id,
                                    language=args.language, prefer=args.prefer)
        args.file_path = str(downloaded.path)
        args.mp3_meta = {**downloaded.as_meta(), **args.mp3_meta}
        if not args.output and not args.text_only:
            args.output = str(Path(downloaded.path).with_suffix(f".{args.fmt}").name)
    if args.name and not args.output:
        args.output = f"{args.name}.narration.txt" if args.text_only else f"{args.name}.{args.fmt}"

    book = None
    if args.file_path:
        configs = dict(first_page=args.first_page, last_page=args.last_page,
                       force_ocr=args.force_ocr, use_docling=args.docling)
        selection = args.chapters or ("1" if args.preview else None)
        book = core.prepare_document(args.file_path, args.engine, args.normalizer, configs,
                                     args.preset, args.lexicon, selection)
    if args.preview:
        text = book.as_text() if book else core.apply_lexicon(core.PREVIEW_TEXT, core.load_lexicon(args.lexicon))
        sample = split_text(text, min(450, core.get_engine(args.engine).max_chars))[0]
        path = core.preview_voice(args.voice, args.speed, args.engine, text=sample, open_after=not args.json)
        log.info("Preview: %s", path)
        return {"preview": path, "voice": args.voice, "engine": args.engine}

    if args.inspect or args.text_only:
        info = dict(title=book.title, author=book.author, words=book.word_count, warnings=book.warnings,
                    provenance=book.provenance, listening_seconds=round(book.duration_seconds(args.speed)),
                    chapters=[{"number": n, "title": ch.title, "words": len(ch.text.split())}
                              for n, ch in zip(book.provenance["chapter_numbers"], book.chapters, strict=True)])
        if core.get_engine(args.engine).name == "kokoro":
            # Reference throughput from the local Apple Silicon benchmark, not a device measurement.
            info["generation_seconds_at_24x"] = round(book.duration_seconds(args.speed) / 24)
        if args.text_only:
            if args.output and Path(args.output).suffix.lower() != ".txt":
                raise ValueError("--text-only requires a .txt output path.")
            info["text"] = core.save_narration(book, args.output)
            log.info("Wrote %s", info["text"])
        if not args.json and args.inspect:
            print(f"{book.title} — {book.author or 'Unknown author'}")
            print(f"{len(book.chapters)} chapters · {book.word_count:,} words · "
                  f"about {info['listening_seconds'] / 60:.1f} minutes of narration")
            if "generation_seconds_at_24x" in info:
                print(f"Approximate Kokoro generation time at 24×: {info['generation_seconds_at_24x']} seconds")
            for ch in info["chapters"]:
                print(f"{ch['number']:>3}. {ch['title']} ({ch['words']:,} words)")
            for key in ("normalization_counts", "excluded_blocks", "ocr_pages", "unreadable_pages"):
                if counts := book.provenance.get(key):
                    print(f"{key.replace('_', ' ').capitalize()}: {counts}")
        for warning in book.warnings:
            log.warning("%s", warning)
        return info

    result = core.render_audiobook(book, args.output, mp3_meta=args.mp3_meta, voice=args.voice, speed=args.speed,
                                   engine=args.engine, fmt=args.fmt, write_text_file=args.save,
                                   write_transcript=args.transcript, resume=not args.no_resume,
                                   cache_dir=args.cache_dir, on_event=_progress)
    speech = result.speech
    files = [p for p in (result.path, result.text_path, speech.transcript) if p]
    log.info("Wrote %s", ", ".join(map(str, files)))
    return dict(files=files, voice=speech.voice, engine=speech.engine, duration_ms=speech.duration_ms,
                chapters=len(speech.chapters), reused=speech.reused, stage_seconds=result.stage_seconds, warnings=result.warnings)


if __name__ == "__main__":
    raise SystemExit(main())
