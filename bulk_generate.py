"""Convert every supported document in a folder.

Takes the folder as an argument. The previous version defaulted to ``Path("")``
— the current directory — and renamed every entry it found in place before
converting, which was a footgun waiting to be pointed at a source tree. Renaming
is now opt-in via ``--rename``.
"""

import argparse
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import sys
from pathlib import Path

import echo_app.constants as ec
import echo_app.core as core
from echo.audio.assemble import FORMATS
from echo_app.extractors import SUPPORTED_SUFFIXES

log = logging.getLogger(__name__)


def _clean_filename(filename: str) -> str:
    stem = Path(filename).stem.lower().replace(" ", "_")
    stem = re.sub(r"[^a-z0-9_]", "", stem)
    return stem + Path(filename).suffix.lower()


def _output_path(input_file: Path, fmt: str) -> Path:
    directory = Path(ec.OUTPUT_FOLDER) if ec.OUTPUT_FOLDER else input_file.parent
    return (directory / input_file.name).with_suffix(f".{fmt}")


def plan_batch(sources, fmt, rename=False, overwrite=False):
    """Resolve the entire batch before any rename or output write."""
    jobs = []
    targets = set()
    for source in sources:
        renamed = source.with_name(_clean_filename(source.name)) if rename else source
        if renamed.suffix.lower() not in SUPPORTED_SUFFIXES:
            raise ValueError(f"Cannot derive a filename from {source.name}. Run without --rename.")
        if renamed != source and renamed.exists():
            raise ValueError(f"Rename would replace {renamed}.")
        output = _output_path(renamed, fmt)
        key = str(output.resolve()).casefold()
        if key in targets:
            raise ValueError(f"Multiple documents would write {output}. Rename one source.")
        if output.exists() and not overwrite:
            raise ValueError(f"{output} already exists. Choose --overwrite to replace existing audio.")
        if output.is_symlink() or (output.exists() and output.stat().st_nlink > 1):
            raise ValueError(f"Refusing to overwrite linked output {output}.")
        targets.add(key)
        jobs.append((source, renamed, output))
    return jobs


def convert_batch(jobs, args):
    """Prepare one book ahead and overlap assembly, with one synthesis in flight."""
    failures = []

    def render(book, output, ready):
        def event(progress):
            if progress.stage == "assembly":
                ready.set()

        try:
            result = core.render_audiobook(
                book, output, engine=args.engine, voice=args.voice, speed=args.speed,
                fmt=args.fmt, cache_dir=args.cache_dir, on_event=event,
            )
            log.info("Wrote %s", result.path)
        finally:
            ready.set()

    def finish(source, future):
        try:
            future.result()
        except Exception as ex:
            log.error("Failed on %s: %s", source.name, ex)
            failures.append(source.name)

    pending = []
    ready = Event()
    ready.set()
    with ThreadPoolExecutor(max_workers=2) as workers:
        for source, renamed, output in jobs:
            if len(pending) == 2:
                finish(*pending.pop(0))
            try:
                if renamed != source:
                    source.rename(renamed)
                book = core.prepare_document(renamed, engine=args.engine, preset=args.preset, lexicon=args.lexicon)
            except Exception as ex:
                log.error("Failed on %s: %s", renamed.name, ex)
                failures.append(renamed.name)
                continue
            ready.wait()
            ready = Event()
            pending.append((renamed, workers.submit(render, book, output, ready)))
        for pair in pending:
            finish(*pair)
    return failures


def main(argv: list[str] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", help="Directory of documents to convert.")
    parser.add_argument("-e", "--engine", default=ec.DEFAULT_ENGINE)
    parser.add_argument("-v", "--voice", default=None)
    parser.add_argument("-s", "--speed", type=float, default=None)
    parser.add_argument("-f", "--format", dest="fmt", choices=FORMATS, default=ec.DEFAULT_FORMAT)
    parser.add_argument("--rename", action="store_true", help="Normalize source filenames in place first.")
    parser.add_argument("--overwrite", action="store_true", help="Allow replacing existing audio files.")
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--preset", choices=core.PRESETS, default="natural")
    parser.add_argument("--lexicon")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format=ec.LOG_FORMAT, datefmt=ec.LOG_DATE_FORMAT, stream=sys.stdout)

    folder = Path(args.folder).expanduser().resolve()
    if not folder.is_dir():
        parser.error(f"{folder} is not a directory")

    sources = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES)
    sources = [p for p in sources if not p.name.lower().endswith(".narration.txt")]
    if not sources:
        log.warning(f"No {', '.join(SUPPORTED_SUFFIXES)} files found in {folder}")
        return 1

    log.info(f"Converting {len(sources)} file(s) from {folder}")
    try:
        jobs = plan_batch(sources, args.fmt, args.rename, args.overwrite)
        args.voice = core.validate_voice(args.engine, args.voice)
        if args.speed is not None and not 0.5 <= args.speed <= 3:
            raise ValueError("Speed must be between 0.5 and 3.")
        core.load_lexicon(args.lexicon)
    except (ValueError, RuntimeError, OSError) as ex:
        log.error("%s", ex)
        return 1
    failures = convert_batch(jobs, args)
    if failures:
        log.error(f"{len(failures)} file(s) failed: {', '.join(failures)}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
