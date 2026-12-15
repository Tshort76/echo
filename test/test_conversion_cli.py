"""Application workflow tests independent of installed speech runtimes."""
import json
from pathlib import Path
from threading import Event

import pytest

import bulk_generate
import create_audio
from echo import SpeechProgress, SpeechResult
from echo_app import core, narration


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setattr(narration, "global_lexicon_path", lambda: tmp_path / "global.json")
    monkeypatch.setattr(core.ec, "OUTPUT_FOLDER", "")
    path = tmp_path / "story.md"
    path.write_text("# One\n\nSee pages 12–15 for SQL.\n\n# Two\n\nHer name was Ada.", encoding="utf-8")
    return path


def test_inspection_and_export_need_no_speech_dependencies(source, monkeypatch, capsys):
    monkeypatch.setattr(core, "validate_voice", lambda *args: pytest.fail("loaded a model"))
    assert create_audio.main([str(source), "--inspect", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert [chapter["title"] for chapter in info["chapters"]] == ["One", "Two"]
    assert info["provenance"]["normalization_counts"]["numeric_ranges"] == 1
    assert info["listening_seconds"] > 0
    assert create_audio.main([str(source), "--chapters", "2", "--text-only", "--json"]) == 0
    path = Path(json.loads(capsys.readouterr().out)["text"])
    assert path.name == "story.narration.txt"
    assert "Ada" in path.read_text() and "SQL" not in path.read_text()


@pytest.mark.parametrize("selection", ["0", "2-1", "1,3", "all", "1-99999999999", "1,"])
def test_invalid_chapter_selections_are_rejected(source, selection):
    with pytest.raises(ValueError):
        core.prepare_document(source, chapters=selection)


def test_pronunciations_are_scoped_and_non_recursive(source):
    narration.global_lexicon_path().write_text(json.dumps({"SQL": "sequel", "Ada": "Ayda"}))
    lexicon = source.with_suffix(".yaml")
    lexicon.write_text('pronunciations:\n  SQL: "S Q L"\n  S: "ess"\n')
    book = core.prepare_document(source, lexicon=lexicon, chapters="2,1-2")
    assert len(book.chapters) == 2
    assert "S Q L" in book.chapters[0].text and "Ayda" in book.chapters[1].text
    assert "SQL" in book.original_text
    assert core.apply_lexicon("SQL SQLite", {"SQL": "sequel"}) == "sequel SQLite"
    with pytest.raises(ValueError):
        core.prepare_document(source, lexicon={"SQL": ""})


def test_save_never_replaces_source_even_via_alias(source):
    book = core.prepare_document(source)
    before = source.read_bytes()
    alias = source.with_suffix(".txt")
    alias.hardlink_to(source)
    for path in [source, alias]:
        with pytest.raises(ValueError, match="overwrite"):
            core.save_narration(book, path)
    assert source.read_bytes() == before


def test_save_and_transcript_report_actual_outputs(tmp_path, source, monkeypatch, capsys):
    path = tmp_path / "input.txt"
    path.write_text("Read pages 12–15.")
    monkeypatch.setattr(core, "validate_voice", lambda *args: "af_heart")

    def render(script, out, **kwargs):
        assert "12 to 15" in script.as_text()
        out.touch()
        return SpeechResult(out, [], 1200, engine="kokoro", voice=kwargs["voice"])

    monkeypatch.setattr(core, "speak_script", render)
    assert create_audio.main([str(path), "--save", "--transcript", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [Path(p).name for p in result["files"]] == ["input.m4b", "input.narration.txt"]
    assert path.read_text() == "Read pages 12–15."
    assert "transcript" in result["warnings"][-1]


def test_edit_preserved_and_split_after_expansion(source):
    book = core.prepare_document(source, preset="audiobook")
    book.chapters[0].text = "One.\n\n" + "This sentence is new. " * 8
    script = book.to_script(32)
    assert all(len(part) <= 32 for part in script.utterances())
    assert script.chapters[0].utterances[0].pause_after_ms == 800
    assert script.chapters[0].utterances[-1].pause_after_ms == 1200
    assert script.utterances()[-1].pause_after_ms == 0
    assert script.as_text().count("This sentence is new.") == 8


def test_preview_uses_selected_book_and_voice(source, monkeypatch, capsys):
    monkeypatch.setattr(core, "validate_voice", lambda engine, voice: voice)
    def preview(voice, speed, engine, *, text, open_after):
        assert voice == "af_bella" and speed == 1.2 and "Ada" in text and "SQL" not in text
        assert not open_after
        return source.with_suffix(".wav")
    monkeypatch.setattr(core, "preview_voice", preview)
    assert create_audio.main([str(source), "--preview", "-v", "af_bella", "-s", "1.2",
                              "--chapters", "2", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["preview"].endswith(".wav")


def test_bad_voice_stops_before_research(monkeypatch, capsys):
    monkeypatch.setattr(create_audio, "research", lambda *a, **kw: pytest.fail("started research"))
    monkeypatch.setattr(core.get_engine("kokoro"), "check_available", lambda: None)
    assert create_audio.main(["-r", "test", "--name", "topic", "-e", "kokoro", "-v", "Ryan", "--json"]) == 1
    assert "Ryan" in json.loads(capsys.readouterr().out)["error"]


def test_batch_collisions_are_detected_before_rename(source):
    other = source.with_suffix(".txt")
    other.touch()
    with pytest.raises(ValueError, match="Multiple"):
        bulk_generate.plan_batch([source, other], "m4b")
    other = source.with_name("Story!.md")
    other.touch()
    with pytest.raises(ValueError, match="Rename"):
        bulk_generate.plan_batch([other], "m4b", rename=True)
    assert source.exists() and other.exists()


def test_batch_allows_assembly_overlap_only(source, monkeypatch):
    other = source.with_name("z.md")
    other.write_text("The second story.")
    first_assembled = Event()
    second_started = Event()
    monkeypatch.setattr(core, "validate_voice", lambda *a: "af_heart")

    def render(book, output, on_event, **kwargs):
        if output.stem == "story":
            first_assembled.set()
            on_event(SpeechProgress("assembly", None, None, 2, 20, 20, 1200, 1))
            assert second_started.wait(5)
        else:
            assert first_assembled.is_set()
            second_started.set()
        return SpeechResult(output, [], 1200)

    monkeypatch.setattr(core, "render_audiobook", render)
    assert bulk_generate.main([str(source.parent)]) == 0
    assert second_started.is_set()
