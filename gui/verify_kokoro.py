"""Run an end-to-end check from the same executable that starts the desktop."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from PySide6.QtWidgets import QApplication

from echo.audio.mp3_utils import configure_ffmpeg
from echo_app.core import get_engine
from gui.workers import ConversionWorker


def verify_kokoro() -> int:
    app = QApplication([sys.argv[0]])
    engine = get_engine("kokoro")
    engine.check_available()
    ffmpeg = configure_ffmpeg()
    if not ffmpeg or (getattr(sys, "frozen", False) and not Path(ffmpeg).is_relative_to(sys._MEIPASS)):
        raise RuntimeError(f"Missing bundled ffmpeg: {ffmpeg}")
    with TemporaryDirectory(prefix="echo-kokoro-") as folder:
        source = Path(folder) / "sample.md"
        source.write_text(
            "# Departure\n\nThe first ferry left at dawn.\n\n"
            "# Arrival\n\nWe read an ebook on the way to the island.\n", encoding="utf-8"
        )
        output = source.with_suffix(".m4b")
        worker = ConversionWorker(
            str(source), str(output), "af_heart", 1.0, {}, False, {}, engine="kokoro", fmt="m4b",
            normalizer="off", resume=False,
        )
        results = []
        worker.message.connect(print)
        worker.warnings.connect(lambda _: worker.answer_warnings(False))
        worker.rendered.connect(results.append)
        worker.finished.connect(app.quit)
        worker.start()
        app.exec()
        worker.wait()
        if not results:
            return 1
        speech = results[0].speech
        pcm = subprocess.check_output([
            ffmpeg, "-v", "error", "-i", str(output), "-ac", "1", "-ar", "16000", "-f", "s16le", "-",
        ])
        if len(speech.chapters) != 2 or len(pcm) < 64000 or max(memoryview(pcm).cast("h")) < 500:
            raise RuntimeError("Expected two chapters and audible speech.")
        print(f"Verified {speech.engine}/{speech.voice}: 2 chapters, {len(pcm) / 32000:.2f}s decoded, {ffmpeg}")
    return 0
