"""Background worker threads for long-running backend operations.

Everything in the ``echo`` pipeline is blocking (and synthesis spins up its own
asyncio loop), so it must run off the Qt main thread to keep the UI responsive.
Each worker is a ``QThread`` that:

* installs a temporary logging handler to forward backend log lines to the UI,
* forwards structured progress events independently of log verbosity, and
* reports success/failure via Qt signals, which are delivered safely to the main
  thread.
"""

from __future__ import annotations

import logging
import traceback
from pathlib import Path
from threading import Event

from PySide6.QtCore import QThread, Signal

import echo_app.core as core

# Loggers whose output we surface in the UI while a job runs.
_CAPTURED_LOGGERS = ("echo", "echo_app", "__main__")


class _SignalLogHandler(logging.Handler):
    """Routes backend log records to a worker's Qt signals.

    Runs in the worker thread; the signals it emits are queued to the main
    thread automatically by Qt, so this is safe.
    """

    def __init__(self, on_message, level=logging.INFO):
        super().__init__(level=level)
        self._on_message = on_message
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._on_message(self.format(record))
        except Exception:  # never let logging break the job
            pass


class _BaseWorker(QThread):
    """Shared plumbing: log capture + uniform result signals."""

    progress = Signal(object)  # SpeechProgress
    message = Signal(str)  # a line of backend log output
    succeeded = Signal(str)  # path to the produced file
    failed = Signal(str)  # human-readable error text
    cancelled = Signal()

    # Verbosity of the captured backend logs; subclasses may override per-run.
    _level = logging.INFO

    def _run_captured(self, work) -> None:
        """Run ``work()`` with backend logging piped into ``self`` signals."""
        level = self._level
        from echo import SynthesisCancelled

        handler = _SignalLogHandler(self.message.emit, level)
        touched = []
        for name in _CAPTURED_LOGGERS:
            lg = logging.getLogger(name)
            # Remember prior level so we can restore it, then apply the chosen
            # verbosity (e.g. ERROR shows only errors, DEBUG shows everything).
            touched.append((lg, lg.level))
            lg.setLevel(level)
            lg.addHandler(handler)
        try:
            result = work()
            self.succeeded.emit(str(result))
        except SynthesisCancelled:
            self.cancelled.emit()
        except Exception as exc:
            self.message.emit(traceback.format_exc())
            self.failed.emit(str(exc) or exc.__class__.__name__)
        finally:
            for lg, prior in touched:
                lg.removeHandler(handler)
                lg.setLevel(prior)


class ConversionWorker(_BaseWorker):
    """Runs the full document-to-audiobook pipeline for the Convert view."""

    warnings = Signal(list)
    rendered = Signal(object)

    def __init__(
        self,
        file_path: str,
        output_path: str,
        voice: str,
        speed: float,
        meta: dict,
        save_text: bool,
        parser_configs: dict,
        engine: str = None,
        fmt: str = None,
        normalizer: str = None,
        write_transcript: bool = False,
        resume: bool = True,
        log_level: int = logging.INFO,
        prepared=None,
        preset: str = "natural",
        lexicon: dict | None = None,
        cache_dir: str | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self._level = log_level
        from echo import SpeechControl

        self.control = SpeechControl()
        self._warning_answer = Event()
        self._args = dict(
            file_path=file_path,
            output_path=output_path,
            mp3_meta=meta,
            voice=voice,
            speed=speed,
            engine=engine,
            fmt=fmt,
            normalizer=normalizer,
            write_text_file=save_text,
            write_transcript=write_transcript,
            resume=resume,
            parser_configs=parser_configs,
            preset=preset,
            lexicon=lexicon,
            cache_dir=cache_dir,
            prepared=prepared,
            control=self.control,
            on_event=self.progress.emit,
        )

    def run(self) -> None:
        self._run_captured(self._convert)

    def _convert(self) -> Path:
        from echo import SynthesisCancelled

        args = self._args
        args["voice"] = core.validate_voice(args["engine"], args["voice"])
        if args["prepared"] is None:
            prepared = core.prepare_document(**{
                key: args[key] for key in ("file_path", "engine", "normalizer", "parser_configs", "preset", "lexicon")
            })
            if prepared.warnings and not self.control.cancelled:
                self.warnings.emit(prepared.warnings)
                self._warning_answer.wait()
            args["prepared"] = prepared
        if self.control.cancelled:
            raise SynthesisCancelled("Conversion cancelled")
        result = core.render_audiobook(**{
            key: value for key, value in args.items()
            if key not in ("file_path", "normalizer", "parser_configs", "preset", "lexicon")
        })
        self.rendered.emit(result)
        return result.path

    def answer_warnings(self, proceed: bool) -> None:
        if not proceed:
            self.control.cancel()
        self._warning_answer.set()

    def cancel(self) -> None:
        self.answer_warnings(False)


class PreparationWorker(QThread):
    def __init__(self, **params):
        super().__init__()
        self._params = params
        self.result = None
        self.error = ""

    def run(self) -> None:
        try:
            self.result = core.prepare_document(**self._params)
        except Exception as exc:
            self.error = str(exc) or exc.__class__.__name__


class GutenbergSearchWorker(QThread):
    """Searches the Project Gutenberg catalogue off the main thread.

    Not a ``_BaseWorker``: its result is a list of catalogue records rather than a
    path, and it has no progress to report.
    """

    results = Signal(list)  # list[GutenbergBook]
    failed = Signal(str)

    def __init__(self, title: str, author: str = "", language: str = "en", parent=None):
        super().__init__(parent)
        self._title = title
        self._author = author
        self._language = language

    def run(self) -> None:
        try:
            import echo_app.gutenberg as gutenberg

            self.results.emit(
                gutenberg.search(self._title, self._author or None, language=self._language)
            )
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__)


class GutenbergDownloadWorker(QThread):
    """Downloads a chosen book (and its cover art) off the main thread."""

    downloaded = Signal(object)  # DownloadedBook
    message = Signal(str)
    failed = Signal(str)

    def __init__(self, book, prefer: str = "epub", parent=None):
        super().__init__(parent)
        self._book = book
        self._prefer = prefer

    def run(self) -> None:
        handler = _SignalLogHandler(self.message.emit)
        logger = logging.getLogger("echo_app.gutenberg")
        prior = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            import echo_app.gutenberg as gutenberg

            self.downloaded.emit(gutenberg.download(self._book, prefer=self._prefer))
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(prior)


class ResearchWorker(QThread):
    """Runs a Gemini Deep Research job off the main thread.

    A run takes 2–15 minutes, so this reports progress as it goes rather than
    leaving the dialog on a spinner, and supports cancelling.
    """

    finished_ok = Signal(object)  # ResearchResult
    message = Signal(str)
    failed = Signal(str)

    def __init__(self, topic: str, name: str, agent: str, keep: bool, parent=None):
        super().__init__(parent)
        self._topic = topic
        self._name = name
        self._agent = agent
        self._keep = keep
        self._researcher = None
        self._cancelled = False

    def run(self) -> None:
        try:
            import echo_app.constants as ec
            from echo_app.research import DeepResearcher

            self._researcher = DeepResearcher()
            result = self._researcher.run(
                self._topic,
                self._name,
                agent=self._agent,
                keep_dir=ec.RESEARCH_DIR if self._keep else None,
                on_progress=self.message.emit,
            )
            if self._cancelled:
                return
            self.finished_ok.emit(result)
        except Exception as exc:
            if not self._cancelled:
                self.failed.emit(str(exc) or exc.__class__.__name__)

    def cancel(self) -> None:
        """Stop reporting, and shorten the deadline so the poll loop gives up.

        The interaction itself is cancelled server-side by ``DeepResearcher`` when its
        timeout trips, so a cancelled job is not left running and billed.
        """
        self._cancelled = True
        if self._researcher is not None:
            self._researcher.timeout_seconds = 0.0


class PreviewWorker(_BaseWorker):
    """Synthesizes a short spoken sample for a voice and opens it in the OS player.

    The work itself lives in ``core.preview_voice`` — this only moves it off the UI
    thread. It used to carry its own copy, with different sample text and its own
    temp-file naming.
    """

    def __init__(self, voice: str, speed: float, engine: str = None, text: str | None = None, parent=None):
        super().__init__(parent)
        self._voice = voice
        self._speed = speed
        self._engine = engine
        self._text = text

    def run(self) -> None:
        self._run_captured(self._make_and_open)

    def _make_and_open(self) -> str:
        return str(core.preview_voice(self._voice, self._speed, engine=self._engine, text=self._text))


def open_in_default_app(path: Path) -> None:
    """Open ``path`` with the platform's default application, cross-platform."""
    core.open_in_default_app(path)
