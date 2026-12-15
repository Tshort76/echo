"""The library entry point: chapters of text in, one chaptered file out."""

import subprocess
import sys
from threading import Event, Thread

import pytest
from mutagen.id3 import ID3
from mutagen.mp4 import MP4

import echo
from echo import (
    Chapter,
    EngineUnavailable,
    Script,
    ScriptChapter,
    SpeechControl,
    SynthesisCancelled,
    SynthesisError,
    Utterance,
    speak_chapters,
    speak_script,
    split_text,
)
from echo.audio.assemble import audio_duration_ms
from echo.audio.engines.base import SynthOutput
from echo.audio.mp3_utils import configure_ffmpeg
from echo.audio.wav import write_pcm16_wav
from echo.script import Timing
from test.test_synthesis import FakeEngine

pytestmark = pytest.mark.skipif(configure_ffmpeg() is None, reason="ffmpeg not available")

CHAPTERS = [Chapter("Opening", "First words."), Chapter("Europe", "Second words."), Chapter("Close", "Last.")]


class SlowEngine(FakeEngine):
    """Cannot vary its rate, so the assembler applies speed with atempo."""

    supports_speed = False


class TestSpeakChapters:
    def test_mp3_carries_id3_chapters_matching_the_returned_marks(self, tmp_path):
        result = speak_chapters(CHAPTERS, tmp_path / "out.mp3", engine=FakeEngine(), title="Digest")

        assert result.path == tmp_path / "out.mp3"
        assert [m.title for m in result.chapters] == ["Opening", "Europe", "Close"]
        title, start, end = result.chapters[1]  # unpacks as a tuple
        assert (title, start, end) == ("Europe", 1000, 2000)
        assert result.duration_ms == 3000

        tags = ID3(result.path)
        toc = tags.getall("CTOC")[0]
        chaps = sorted(tags.getall("CHAP"), key=lambda c: c.start_time)
        assert toc.child_element_ids == [c.element_id for c in chaps]
        assert [(c.sub_frames["TIT2"].text[0], c.start_time, c.end_time) for c in chaps] == [
            tuple(m) for m in result.chapters
        ]
        assert tags["TIT2"].text == ["Digest"]

    def test_chap_frames_are_stored_in_time_order_whatever_the_title_lengths(self, tmp_path):
        # Readers that ignore the CTOC list chapters in file order.
        chapters = [Chapter("A much longer opening title", "One."), Chapter("B", "Two."), Chapter("Mid", "Three.")]
        result = speak_chapters(chapters, tmp_path / "out.mp3", engine=FakeEngine(), cover=None, title="T")
        stored = ID3(result.path).getall("CHAP")  # file order
        assert [c.sub_frames["TIT2"].text[0] for c in stored] == ["A much longer opening title", "B", "Mid"]

    def test_m4b_gets_native_chapters(self, tmp_path):
        result = speak_chapters(CHAPTERS, tmp_path / "out.m4b", engine=FakeEngine())
        assert MP4(result.path).chapters is not None
        assert [c.title for c in MP4(result.path).chapters] == ["Opening", "Europe", "Close"]

    def test_a_chapter_never_shares_a_chunk_with_its_neighbour(self, tmp_path):
        engine = FakeEngine()
        speak_chapters(CHAPTERS, tmp_path / "out.mp3", engine=engine)
        assert sorted(engine.texts) == sorted(["First words.", "Second words.", "Last."])

    def test_long_chapters_are_split_to_the_engine_limit(self, tmp_path):
        engine = FakeEngine()  # max_chars = 1000
        speak_chapters([Chapter("Long", "A sentence of words. " * 200)], tmp_path / "out.mp3", engine=engine)
        assert len(engine.texts) > 1
        assert all(len(t) <= engine.max_chars for t in engine.texts)

    def test_speed_applied_by_ffmpeg_scales_the_chapter_marks(self, tmp_path):
        result = speak_chapters(CHAPTERS, tmp_path / "out.mp3", engine=SlowEngine(), speed=2.0)
        assert [(m.start_ms, m.end_ms) for m in result.chapters] == [(0, 500), (500, 1000), (1000, 1500)]

    def test_format_comes_from_the_suffix_and_an_unknown_one_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="output format"):
            speak_chapters(CHAPTERS, tmp_path / "out.wav", engine=FakeEngine())


class VoiceCheckingEngine(FakeEngine):
    """Rejects one voice before synthesis."""

    def check_voice(self, voice):
        if voice == "missing":
            raise EngineUnavailable("model missing does not exist")


class TestFailFast:
    def test_an_unusable_voice_fails_before_any_chunk_is_tried(self, tmp_path):
        engine = VoiceCheckingEngine()
        with pytest.raises(EngineUnavailable, match="missing"):
            speak_chapters(CHAPTERS, tmp_path / "out.mp3", engine=engine, voice="missing")
        assert engine.calls == 0

    @pytest.mark.parametrize("resume,mentions_kept", [(False, False), (True, True)])
    def test_failure_mentions_kept_chunks_only_when_they_are_kept(self, tmp_path, resume, mentions_kept):
        with pytest.raises(SynthesisError) as err:
            speak_chapters(
                CHAPTERS, tmp_path / "out.mp3", engine=FakeEngine(fail_always_at={1}), retry_backoff=0,
                resume_dir=tmp_path / "resume" if resume else None,
            )
        assert ("kept in" in str(err.value)) is mentions_kept


class TestFilesystem:
    def test_nothing_is_left_beside_the_output_or_in_work_dir(self, tmp_path):
        out_dir, work = tmp_path / "out", tmp_path / "work"
        speak_chapters(CHAPTERS, out_dir / "out.mp3", engine=FakeEngine(), work_dir=work)
        assert [p.name for p in out_dir.iterdir()] == ["out.mp3"]
        assert list(work.iterdir()) == []

    def test_work_dir_is_cleaned_after_a_failure_too(self, tmp_path):
        work = tmp_path / "work"
        with pytest.raises(SynthesisError):
            speak_chapters(
                CHAPTERS, tmp_path / "out.mp3", engine=FakeEngine(fail_always_at={1}), work_dir=work, retry_backoff=0
            )
        assert list(work.iterdir()) == []

    def test_resume_dir_survives_failure_and_is_reused(self, tmp_path):
        resume = tmp_path / "resume"
        with pytest.raises(SynthesisError):
            speak_chapters(
                CHAPTERS, tmp_path / "out.mp3", engine=FakeEngine(fail_always_at={2}), resume_dir=resume,
                retry_backoff=0,
            )
        assert len(list(resume.glob("*.wav"))) == 2

        engine = FakeEngine()
        speak_chapters(CHAPTERS, tmp_path / "out.mp3", engine=engine, resume_dir=resume)
        assert engine.texts == ["Last."]
        assert not resume.exists()


class TestProgress:
    def test_reports_done_and_total_in_utterances(self, tmp_path):
        seen = []
        speak_chapters(CHAPTERS, tmp_path / "out.mp3", engine=FakeEngine(), on_progress=lambda d, t: seen.append((d, t)))
        assert seen[0] == (0, 3)
        assert seen[-1] == (3, 3)

    def test_a_broken_callback_does_not_fail_the_run(self, tmp_path):
        def boom(done, total):
            raise RuntimeError("ui went away")

        result = speak_chapters(CHAPTERS, tmp_path / "out.mp3", engine=FakeEngine(), on_progress=boom)
        assert result.path.exists()

    def test_reports_chapter_and_stages(self, tmp_path):
        seen = []
        result = speak_chapters(CHAPTERS, tmp_path / "out.m4b", engine=FakeEngine(), on_event=seen.append)
        assert seen[0].stage == "synthesis"
        assert (seen[0].chapter, seen[0].chapter_index, seen[0].chapter_count) == ("Opening", 1, 3)
        assert seen[0].total_chars == sum(len(c.text) for c in CHAPTERS)
        assert [e.stage for e in seen[-3:]] == ["assembly", "metadata", "done"]
        assert seen[-1].completed_chars == seen[-1].total_chars
        assert seen[-1].audio_ms == result.duration_ms
        assert set(result.stage_seconds) == {"synthesis", "assembly", "metadata"}


class SerialEngine(FakeEngine):
    max_concurrency = 1


class TestControl:
    def test_cancel_stops_at_chunk_boundary_and_keeps_existing_output_and_resume(self, tmp_path):
        control = SpeechControl()
        out = tmp_path / "out.m4b"
        out.write_bytes(b"existing audiobook")
        resume = tmp_path / "resume"
        resume.mkdir()
        unrelated = resume / "notes.txt"
        unrelated.write_text("original notes")

        def cancel_after_first(event):
            if event.stage == "synthesis" and event.completed_chars > 0:
                control.cancel()

        engine = SerialEngine(with_timings=True)
        with pytest.raises(SynthesisCancelled):
            speak_chapters(CHAPTERS, out, engine=engine, resume_dir=resume, control=control, on_event=cancel_after_first)
        assert engine.calls == 1
        assert out.read_bytes() == b"existing audiobook"
        assert len(list(resume.glob("*.wav"))) == 1

        engine = SerialEngine(with_timings=True)
        result = speak_chapters(CHAPTERS, out, engine=engine, resume_dir=resume, transcript=True)
        assert engine.calls == 2
        assert result.reused == 1
        srt = result.transcript.read_text()
        assert all(chapter.text in srt for chapter in CHAPTERS)
        assert list(resume.iterdir()) == [unrelated]

    def test_pause_waits_before_next_utterance(self, tmp_path):
        control = SpeechControl()
        paused = Event()
        finished = Event()
        engine = SerialEngine()
        errors = []

        def pause_after_first(event):
            if event.stage == "synthesis" and event.completed_chars == len(CHAPTERS[0].text):
                control.pause()
                paused.set()

        def convert():
            try:
                speak_chapters(
                    CHAPTERS, tmp_path / "out.m4b", engine=engine, control=control, on_event=pause_after_first,
                )
            except Exception as error:
                errors.append(error)
            finally:
                finished.set()

        thread = Thread(target=convert)
        thread.start()
        try:
            assert paused.wait(5)
            assert not finished.wait(0.12)
            assert engine.calls == 1
        finally:
            control.resume()
            thread.join(5)
        assert finished.is_set()
        assert not errors
        assert engine.calls == 3

    def test_cancel_during_finalizing_preserves_prior_output(self, tmp_path):
        control = SpeechControl()
        out = tmp_path / "out.m4b"
        out.write_bytes(b"existing audiobook")

        def cancel_on_metadata(event):
            if event.stage == "metadata":
                control.cancel()

        with pytest.raises(SynthesisCancelled):
            speak_chapters(CHAPTERS, out, engine=SerialEngine(), control=control, on_event=cancel_on_metadata)
        assert list(tmp_path.iterdir()) == [out]
        assert out.read_bytes() == b"existing audiobook"


def test_opt_in_cache_reuses_audio_and_timings_after_chapters_move(tmp_path):
    cache = tmp_path / "cache"
    engine = FakeEngine(with_timings=True)
    speak_chapters(CHAPTERS, tmp_path / "first.mp3", engine=engine, cache_dir=cache)
    assert engine.calls == 3

    engine = FakeEngine(with_timings=True)
    result = speak_chapters(
        list(reversed(CHAPTERS)), tmp_path / "new.m4b", engine=engine, cache_dir=cache, transcript=True,
    )
    assert engine.calls == 0
    assert result.reused == 3
    assert result.transcript.exists()
    srt = result.transcript.read_text()
    assert srt.index("Last.") < srt.index("Second words.") < srt.index("First words.")


@pytest.mark.parametrize("fmt", ["m4b", "mp3"])
def test_pauses_account_for_existing_silence_and_shift_chapter_and_cue_timestamps(tmp_path, fmt):
    class ToneEngine(FakeEngine):
        async def synthesize(self, text, voice, speed, out_path):
            write_pcm16_wav(b"\x00\x3f" * 21600 + b"\0\0" * 2400, out_path, rate=24000)
            return SynthOutput(out_path, timings=[Timing(0, 200, text)])

    script = Script([
        ScriptChapter("First", [Utterance("Opening", pause_after_ms=350)]),
        ScriptChapter("Second", [Utterance("Closing", pause_after_ms=1000)]),
    ])
    result = speak_script(script, tmp_path / f"out.{fmt}", engine=ToneEngine(), transcript=True)
    assert result.chapters[1].start_ms == 1250
    assert "00:00:01,250 --> 00:00:01,450" in result.transcript.read_text()
    assert audio_duration_ms(result.path) == pytest.approx(2250, abs=85)


class TestSplitText:
    def test_a_sentence_longer_than_the_limit_is_cut_at_words(self):
        pieces = split_text("word " * 100, max_chars=42)
        assert all(len(p) <= 42 for p in pieces)
        assert " ".join(pieces).split() == ["word"] * 100

    def test_an_unbroken_run_is_cut_as_a_last_resort(self):
        assert all(len(p) <= 10 for p in split_text("x" * 35, max_chars=10))


def test_importing_echo_reads_no_env_file_and_loads_no_app_code(tmp_path):
    (tmp_path / ".env").write_text("DEFAULT_ENGINE=gemini\nECHO_SENTINEL=1\n")
    code = (
        "import os, sys; before = dict(os.environ); import echo; "
        "assert dict(os.environ) == before, 'os.environ changed'; "
        "heavy = {'echo_app', 'dotenv', 'fitz', 'pymupdf', 'ebooklib', 'bs4', 'edge_tts'}; "
        "loaded = sorted(heavy & {m.split('.')[0] for m in sys.modules}); "
        "assert not loaded, loaded"
    )
    root = str(__import__("pathlib").Path(echo.__file__).parent.parent)
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, env={"PYTHONPATH": root}
    )
    assert result.returncode == 0, result.stderr
