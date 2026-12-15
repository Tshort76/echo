"""Dialogs for reviewing prepared text and auditioning the same passage."""

from __future__ import annotations

import difflib
from copy import deepcopy

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from echo.text import split_text
from echo_app.core import PREVIEW_TEXT
from gui import voices
from gui.workers import PreviewWorker


def excerpt(text: str) -> str:
    """Keep a preview short while respecting sentences when possible."""
    return next(iter(split_text(text.strip(), 400)), "")


class VoiceComparison(QDialog):
    """Switch between narrators while keeping the preview text and speed fixed."""

    def __init__(self, engine: str, voice: str, speed: float, text: str, state=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Compare voices")
        self.resize(550, 300)
        self.engine, self.speed, self.state = engine, speed, state
        self.voice = voice
        self._worker = None
        self._choices = voices.load_voices(engine)
        self._favorites_key = f"conversion/favorites/{engine}"
        self._favorites = set(state.value(self._favorites_key, [], type=list)) if state is not None else set()
        self.choices = QComboBox()
        self.choices.setAccessibleName("Voice to preview")
        self._populate(voice)
        self.preview = QPushButton("Play sample")
        self.preview.clicked.connect(self._play)
        self.favorite = QPushButton()
        self.favorite.clicked.connect(self._toggle_favorite)
        self.choices.currentIndexChanged.connect(self._update_favorite)
        self._update_favorite()
        controls = QHBoxLayout()
        controls.addWidget(self.choices, 1)
        controls.addWidget(self.preview)
        controls.addWidget(self.favorite)

        self.text = QPlainTextEdit(excerpt(text) or PREVIEW_TEXT)
        self.text.setAccessibleName("Sample passage")
        self.text.setReadOnly(True)
        self.status = QLabel()
        self.use = QPushButton("Use this voice")
        self.use.setObjectName("primary")
        self.use.clicked.connect(self._choose)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(close)
        actions.addWidget(self.use)

        body = QVBoxLayout(self)
        body.addLayout(controls)
        body.addWidget(self.text, 1)
        body.addWidget(self.status)
        body.addLayout(actions)

    def _populate(self, selected: str) -> None:
        self.choices.clear()
        for voice in sorted(self._choices, key=lambda voice: voice.id not in self._favorites):
            self.choices.addItem(voices.display(voice), voice.id)
        if self.choices.findData(selected) < 0:
            self.choices.addItem(selected, selected)
        self.choices.setCurrentIndex(self.choices.findData(selected))

    def _update_favorite(self) -> None:
        self.favorite.setText("Unfavorite" if self.choices.currentData() in self._favorites else "Favorite")

    def _toggle_favorite(self) -> None:
        voice = self.choices.currentData()
        if voice in self._favorites:
            self._favorites.remove(voice)
        else:
            self._favorites.add(voice)
        if self.state is not None:
            self.state.setValue(self._favorites_key, sorted(self._favorites))
        self._populate(voice)

    def _play(self) -> None:
        if self._worker is not None:
            return
        self.preview.setEnabled(False)
        self.use.setEnabled(False)
        self.status.setText("Generating sample…")
        worker = self._worker = PreviewWorker(
            self.choices.currentData(), self.speed, engine=self.engine, text=self.text.toPlainText(), parent=self
        )
        worker.succeeded.connect(lambda _: self.status.setText("Sample opened in your audio player."))
        worker.failed.connect(self.status.setText)
        worker.finished.connect(self._finished)
        worker.start()

    def _finished(self) -> None:
        worker, self._worker = self._worker, None
        worker.deleteLater()
        self.preview.setEnabled(True)
        self.use.setEnabled(True)

    def _choose(self) -> None:
        self.voice = self.choices.currentData()
        self.accept()

    def reject(self) -> None:
        if self._worker is None:
            super().reject()


class NarrationReview(QDialog):
    """Review and edit exactly the chapters that will be rendered."""

    def __init__(self, prepared, speed: float, compare, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Review text and chapters")
        self.resize(660, 550)
        self._chapters = deepcopy(prepared.chapters)
        self._active = 0
        self._keep = [True] * len(self._chapters)
        self._speed = speed
        self.prepared = prepared

        details = " · ".join(filter(None, (prepared.title, prepared.author)))
        self.heading = QLabel(details or "Narration")
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        self.heading.setObjectName("sectionHeading")
        self.summary = QLabel()
        warning = QLabel("\n".join(prepared.warnings))
        warning.setWordWrap(True)
        warning.setTextFormat(Qt.TextFormat.PlainText)
        warning.setVisible(bool(prepared.warnings))
        self.chapter = QComboBox()
        self.chapter.setAccessibleName("Chapter")
        self.chapter.setMinimumContentsLength(20)
        self.chapter.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.chapter.addItems([chapter.title for chapter in self._chapters])
        self.chapter.currentIndexChanged.connect(self._show_chapter)
        self.include = QCheckBox("Include chapter")
        self.include.setChecked(True)
        self.include.toggled.connect(self._toggle_chapter)
        chapter_row = QHBoxLayout()
        chapter_row.addWidget(self.chapter, 1)
        chapter_row.addWidget(self.include)
        self.editor = QPlainTextEdit(self._chapters[0].text)
        self.editor.setAccessibleName("Narration text")
        audition = QPushButton("Compare voices…")
        audition.clicked.connect(lambda: compare(self.editor.textCursor().selectedText() or self.editor.toPlainText()))
        actions = QHBoxLayout()
        actions.addWidget(audition)
        if prepared.original_text:
            diff = QPushButton("Normalization changes…")
            diff.clicked.connect(self._show_changes)
            actions.addWidget(diff)
        actions.addStretch()
        close = QPushButton("Discard")
        close.clicked.connect(self.reject)
        use = QPushButton("Use reviewed narration")
        use.setObjectName("primary")
        use.clicked.connect(self._apply)
        actions.addWidget(close)
        actions.addWidget(use)
        body = QVBoxLayout(self)
        body.addWidget(self.heading)
        body.addWidget(self.summary)
        body.addWidget(warning)
        body.addLayout(chapter_row)
        body.addWidget(self.editor, 1)
        body.addLayout(actions)
        self._refresh_summary()

    def _store_chapter(self) -> None:
        self._chapters[self._active].text = self.editor.toPlainText().strip()

    def _show_chapter(self, index: int) -> None:
        self._store_chapter()
        self._active = index
        self.editor.setPlainText(self._chapters[index].text)
        self.include.blockSignals(True)
        self.include.setChecked(self._keep[index])
        self.include.blockSignals(False)
        self._refresh_summary()

    def _toggle_chapter(self, keep: bool) -> None:
        self._store_chapter()
        self._keep[self._active] = keep
        self._refresh_summary()

    def _refresh_summary(self) -> None:
        words = sum(len(c.text.split()) for c, keep in zip(self._chapters, self._keep, strict=True) if keep)
        minutes = words / 150 / self._speed
        duration = f"about {minutes:.0f} min" if minutes >= 1 else "under 1 min"
        chapters = sum(self._keep)
        self.summary.setText(f"{chapters} chapter{'s' if chapters != 1 else ''} · {words:,} words · {duration} at {self._speed:g}×")

    def _apply(self) -> None:
        self._store_chapter()
        selection = [chapter for chapter, keep in zip(self._chapters, self._keep, strict=True) if keep]
        if not selection or any(not chapter.text for chapter in selection):
            QMessageBox.warning(self, "Empty narration", "Select at least one chapter and enter text for every included chapter.")
            return
        self.prepared.chapters = selection
        self.accept()

    def _show_changes(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("Normalization changes")
        dialog.resize(580, 410)
        lines = difflib.unified_diff(
            self.prepared.original_text.splitlines(),
            self.prepared.as_text().splitlines(),
            fromfile="Rules only",
            tofile="Prepared narration",
            lineterm="",
        )
        text = QPlainTextEdit("\n".join(lines) or "No text changed.")
        text.setReadOnly(True)
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        body = QVBoxLayout(dialog)
        body.addWidget(text, 1)
        body.addWidget(close)
        dialog.exec()


def edit_pronunciations(parent, mapping: dict[str, str], title: str) -> dict[str, str] | None:
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(465, 300)
    instructions = QLabel("Enter one entry per line as word = pronunciation.")
    editor = QPlainTextEdit("\n".join(f"{word} = {spoken}" for word, spoken in sorted(mapping.items())))
    editor.setAccessibleName("Pronunciations")
    editor.setPlaceholderText("SQL = sequel")
    error = QLabel()
    cancel = QPushButton("Cancel")
    cancel.clicked.connect(dialog.reject)
    save = QPushButton("Save")
    save.setObjectName("primary")
    parsed = {}

    def accept():
        parsed.clear()
        for number, raw in enumerate(editor.toPlainText().splitlines(), 1):
            if not raw.strip():
                continue
            word, separator, spoken = raw.partition("=")
            if not separator or not word.strip() or not spoken.strip():
                error.setText(f"Line {number} needs a word and a pronunciation.")
                return
            parsed[word.strip()] = spoken.strip()
        dialog.accept()

    save.clicked.connect(accept)
    actions = QHBoxLayout()
    actions.addStretch()
    actions.addWidget(cancel)
    actions.addWidget(save)
    body = QVBoxLayout(dialog)
    body.addWidget(instructions)
    body.addWidget(editor, 1)
    body.addWidget(error)
    body.addLayout(actions)
    return parsed if dialog.exec() == QDialog.Accepted else None
