"""Opt in with ECHO_ASR_PYTHON pointing to a Python with mlx-whisper."""
import os
import re
import subprocess
import sys

import pytest

from echo.audio.assemble import configure_ffmpeg
from echo_app import core


@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get("ECHO_ASR_PYTHON"), reason="needs local Kokoro and mlx-whisper")
def test_markers_survive_narration_in_order(tmp_path):
    source = tmp_path / "signals.md"
    source.write_text(
        "# Departure\n\nThe first ship was named Alpha.\n\nThe second ship was named Bravo.\n\n"
        "We found Charlie at the harbor.\n\n# Arrival\n\nDelta reached the island at sunset.\n\n"
        "Echo waited on the beach.\n\nThe final stop was the Hotel.\n", encoding="utf-8",
    )
    book = core.prepare_document(source, engine="kokoro", preset="audiobook", normalizer="off")
    result = core.render_audiobook(book, engine="kokoro", voice="af_heart", cache_dir=tmp_path / "cache")
    assert len(result.speech.chapters) == 2
    assert result.speech.segments >= 6
    second = core.render_audiobook(book, engine="kokoro", voice="af_heart", cache_dir=tmp_path / "cache")
    assert second.speech.reused == result.speech.segments
    pcm = subprocess.check_output([
        configure_ffmpeg(), "-v", "error", "-i", str(second.path), "-ac", "1", "-ar", "16000", "-f", "f32le", "-",
    ])
    script = """
import mlx_whisper, numpy as np, sys
audio = np.frombuffer(sys.stdin.buffer.read(), dtype='<f4').copy()
print(mlx_whisper.transcribe(audio, path_or_hf_repo=sys.argv[1], language='en', temperature=0)['text'])
"""
    transcript = subprocess.check_output(
        [os.environ.get("ECHO_ASR_PYTHON", sys.executable), "-c", script,
         os.environ.get("ECHO_ASR_MODEL", "mlx-community/whisper-tiny")], input=pcm, timeout=180,
    ).decode()
    markers = "alpha bravo charlie delta echo hotel".split()
    assert re.findall(r"\b(?:" + "|".join(markers) + r")\b", transcript.lower()) == markers, transcript
