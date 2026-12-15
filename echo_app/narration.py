"""Editable narration, independent of the speech runtime and desktop UI."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from echo.script import Script, ScriptChapter, Utterance
from echo.text import split_text
from echo_app import constants as ec

PRESETS = ("natural", "audiobook", "technical", "news", "study")


def preset_speed(name: str) -> float:
    if name not in PRESETS:
        raise ValueError(f"Unknown narration preset: {name}")
    return {"news": 1.1, "study": 0.9, "audiobook": 0.95}.get(name, ec.DEFAULT_SPEED)


def global_lexicon_path() -> Path:
    return Path.home() / ".config" / "echo" / "pronunciations.json"


def load_lexicon(source=None) -> dict[str, str]:
    """Merge explicit book overrides over the user's dictionary. Never chain replacements."""
    result = {}
    default = global_lexicon_path()
    for item in (default if default.is_file() else None, source):
        if item is None:
            continue
        if isinstance(item, dict):
            data = item
        else:
            path = Path(item).expanduser()
            raw = path.read_text(encoding="utf-8")
            if path.suffix.lower() in (".yaml", ".yml"):
                import yaml

                try:
                    data = yaml.safe_load(raw)
                except yaml.YAMLError as ex:
                    raise ValueError(f"Invalid YAML in {path}: {ex}") from ex
            else:
                data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("pronunciations"), dict):
            data = data["pronunciations"]
        if not isinstance(data, dict) or any(
            not isinstance(x, str) or not x.strip() for pair in data.items() for x in pair
        ):
            raise ValueError("Pronunciations must map nonempty words or phrases to nonempty strings.")
        result.update(data)
    return result


def apply_lexicon(text: str, mapping: dict[str, str]) -> str:
    if not mapping:
        return text
    terms = "|".join(re.escape(t) for t in sorted(mapping, key=len, reverse=True))
    return re.sub(r"(?<!\w)(?:" + terms + r")(?!\w)", lambda m: mapping[m[0]], text)


def chapter_numbers(selection: str | None, count: int) -> list[int]:
    """One-based inclusive ranges, deduplicated and always in reading order."""
    if selection is None:
        return list(range(1, count + 1))
    selected = set()
    for part in selection.split(","):
        match = re.fullmatch(r"\s*(\d+)(?:\s*-\s*(\d+))?\s*", part)
        if not match:
            raise ValueError("Use chapter numbers or ranges, e.g. 1,3-5.")
        start, end = int(match[1]), int(match[2] or match[1])
        if not 1 <= start <= end <= count:
            raise ValueError(f"Chapter range {part} is outside 1–{count} or reversed.")
        selected.update(range(start, end + 1))
    return sorted(selected)


@dataclass(slots=True)
class PreparedChapter:
    title: str
    text: str
    headings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PreparedDocument:
    source_path: str
    chapters: list[PreparedChapter]
    title: str | None = None
    author: str | None = None
    warnings: list[str] = field(default_factory=list)
    provenance: dict = field(default_factory=dict)
    preset: str = "natural"
    original_text: str = ""
    preparation_seconds: float = 0.0

    def as_text(self) -> str:
        return "\n\n".join(ch.text for ch in self.chapters)

    @property
    def word_count(self) -> int:
        return sum(len(ch.text.split()) for ch in self.chapters)

    def duration_seconds(self, speed: float = 1.0) -> float:
        return self.word_count * 60 / (150 * speed)

    def to_script(self, limit: int) -> Script:
        """Re-split after edits or pronunciation expansion using the target engine's limit."""
        if not self.chapters or limit <= 0:
            raise ValueError("Choose a chapter and a positive chunk size.")
        script = Script(title=self.title, author=self.author)
        pauses = self.preset in ("audiobook", "study")
        for chapter in self.chapters:
            parts = re.split(r"\n\s*\n", chapter.text.strip()) if pauses else [chapter.text]
            items = []
            for i, part in enumerate(parts):
                chunks = [Utterance(piece) for piece in split_text(part, limit)]
                if not chunks:
                    continue
                if pauses:
                    heading = part in chapter.headings or (
                        i == 0 and part.rstrip(". ") == chapter.title.rstrip(". ")
                    )
                    chunks[-1].pause_after_ms = 800 if heading else (350 if self.preset == "study" else 250)
                items.extend(chunks)
            if not items:
                raise ValueError(f"Chapter '{chapter.title}' is empty. Restore or remove it before rendering.")
            if pauses:
                items[-1].pause_after_ms = 1200
            script.chapters.append(ScriptChapter(chapter.title, items))
        if pauses:
            script.chapters[-1].utterances[-1].pause_after_ms = 0
        return script
