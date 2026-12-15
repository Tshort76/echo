"""echo desktop GUI — a PySide6 front end for the document→audiobook pipeline.

Run via ``python echo_gui.py`` from the repo root. This module imports the
``echo`` backend but the backend never imports it: the CLI keeps working with no
knowledge that a GUI exists.

The engine dropdown is driven by the backend registry, so engines that need
setup (an API key, a model download) appear greyed with the reason attached
rather than failing once a conversion has started.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from copy import deepcopy
from importlib.util import find_spec
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, QSettings, QSize, QStandardPaths, Qt, QTimer
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

import echo_app.constants as ec
from echo.audio.assemble import FORMATS
from echo_app.extractors import SUPPORTED_SUFFIXES
from echo_app.narration import PRESETS, global_lexicon_path, load_lexicon, preset_speed
from echo_app.normalize import available_normalizers
from gui import sources as gs
from gui import style as gstyle
from gui import voices as gv
from gui.jobs import ConversionJob, ConversionQueue, write_private_json
from gui.narration import NarrationReview, VoiceComparison, edit_pronunciations, excerpt
from gui.style import apply_theme
from gui.workers import (
    ConversionWorker,
    GutenbergDownloadWorker,
    GutenbergSearchWorker,
    PreparationWorker,
    PreviewWorker,
    ResearchWorker,
    open_in_default_app,
)

SUPPORTED_INPUTS = f"Supported files ({' '.join(f'*{s}' for s in SUPPORTED_SUFFIXES)});;All files (*)"
FORMAT_BLURBS = {
    "m4b": "M4B — audiobook with chapter marks",
    "mp3": "MP3 — plays everywhere, chapters in podcast apps",
}

#: The better-represented languages in Project Gutenberg's catalogue. Not
#: exhaustive — "Any language" covers the rest.
CATALOGUE_LANGUAGES: tuple[tuple[str, str], ...] = (
    ("English", "en"),
    ("French", "fr"),
    ("German", "de"),
    ("Spanish", "es"),
    ("Italian", "it"),
    ("Portuguese", "pt"),
    ("Dutch", "nl"),
    ("Latin", "la"),
    ("Greek", "el"),
    ("Russian", "ru"),
    ("Swedish", "sv"),
    ("Finnish", "fi"),
    ("Danish", "da"),
    ("Hungarian", "hu"),
    ("Polish", "pl"),
    ("Chinese", "zh"),
    ("Japanese", "ja"),
    ("Esperanto", "eo"),
)


# --------------------------------------------------------------------------- #
# Reusable widgets
# --------------------------------------------------------------------------- #
class SpeedControl(QWidget):
    """A slider + label for the playback-speed multiplier (0.5×–3.0×, step 0.05)."""

    _MIN, _MAX, _STEP = 0.5, 3.0, 0.05

    def __init__(self, initial: float = 1.0, parent=None):
        super().__init__(parent)
        self._slider = QSlider(Qt.Horizontal)
        # Slider works in integer "hundredths" so 0.05 steps map cleanly.
        self._slider.setRange(int(self._MIN * 100), int(self._MAX * 100))
        self._slider.setSingleStep(int(self._STEP * 100))
        self._slider.setPageStep(25)
        self._label = QLabel()
        self._label.setMinimumWidth(48)
        self._slider.valueChanged.connect(self._sync_label)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._slider, 1)
        layout.addWidget(self._label)
        self.set_value(initial)

    def _sync_label(self) -> None:
        self._label.setText(f"{self.value():.2f}×")

    def value(self) -> float:
        # Round to the nearest step so we never hand the backend 1.2699999.
        return round(self._slider.value() / 100 / self._STEP) * self._STEP

    def set_value(self, v: float) -> None:
        v = max(self._MIN, min(self._MAX, v))
        self._slider.setValue(int(round(v * 100)))
        self._sync_label()


class VoicePicker(QFrame):
    """A bordered 'voice' component: a filter row (language/gender) above the
    actual voice selector, whose leading audio button previews the voice."""

    def __init__(self, default_voice: str, engine: str = None, parent=None):
        super().__init__(parent)
        self.setObjectName("voicebox")
        self._engine = engine or ec.DEFAULT_ENGINE
        self._all_voices = gv.load_voices(self._engine)
        self._default_voice = default_voice

        self.lang_combo = QComboBox()
        self.gender_combo = QComboBox()
        self.voice_combo = QComboBox()
        # Don't let long voice names dictate the window width — cap the minimum
        # and elide; the full text is still shown in the dropdown popup.
        self.voice_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.voice_combo.setMinimumContentsLength(12)
        # Audio-icon button: previews the selected voice and anchors the row.
        self.preview_btn = QToolButton()
        self.preview_btn.setObjectName("iconbtn")
        self.preview_btn.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_MediaVolume))
        self.preview_btn.setFixedSize(44, 32)
        self.preview_btn.setCursor(Qt.PointingHandCursor)
        self.preview_btn.setToolTip("Preview — play a short sample of this voice")

        self.gender_combo.addItems(["All", "Female", "Male"])
        self._reload_filters()

        self.lang_combo.currentIndexChanged.connect(self._repopulate)
        self.gender_combo.currentIndexChanged.connect(self._repopulate)
        self._repopulate()

        # Selection row: voice selector, with the preview button on its right.
        pick_row = QHBoxLayout()
        pick_row.setContentsMargins(0, 0, 0, 0)
        pick_row.addWidget(self.voice_combo, 1)
        pick_row.addWidget(self.preview_btn)

        grid = QGridLayout(self)
        grid.setContentsMargins(10, 8, 10, 8)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        # Row 0 — filters
        self.filters_btn = QToolButton()
        self.filters_btn.setObjectName("disclosure")
        self.filters_btn.setText("Engine and voice filters")
        self.filters_btn.setCheckable(True)
        self.filters_btn.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.filters_btn.setArrowType(Qt.RightArrow)
        self.filters_btn.toggled.connect(self._toggle_filters)
        self.filters = QWidget()
        filters_row = QHBoxLayout(self.filters)
        filters_row.setContentsMargins(0, 0, 0, 0)
        filters_row.addWidget(QLabel("Language:"))
        filters_row.addWidget(self.lang_combo)
        filters_row.addWidget(QLabel("Gender:"))
        filters_row.addWidget(self.gender_combo)
        filters_row.addStretch(1)
        self.filters.hide()
        grid.setColumnStretch(4, 1)
        grid.addLayout(pick_row, 0, 0, 1, 5)
        grid.addWidget(self.filters_btn, 1, 0, Qt.AlignLeft)
        grid.addWidget(self.filters, 2, 0, 1, 5)

    def _toggle_filters(self, visible: bool) -> None:
        self.filters.setVisible(visible)
        self.filters_btn.setArrowType(Qt.DownArrow if visible else Qt.RightArrow)

    def select_voice(self, voice: str) -> None:
        if self.voice_combo.isEditable():
            self.voice_combo.setEditText(voice)
            return
        if voice and self.voice_combo.findData(voice) < 0:
            self.lang_combo.setCurrentIndex(0)
            self.gender_combo.setCurrentIndex(0)
        row = self.voice_combo.findData(voice)
        if row >= 0:
            self.voice_combo.setCurrentIndex(row)

    def _reload_filters(self) -> None:
        """Rebuild the language list for the current engine's voices."""
        editable = not self._all_voices
        self.voice_combo.setEditable(editable)
        if editable:
            # The engine can't enumerate voices — let the user type one.
            self.voice_combo.setEditText(self._default_voice)

        self.lang_combo.blockSignals(True)
        self.lang_combo.clear()
        self.lang_combo.addItem("All", None)
        for lang in gv.languages(self._all_voices):
            self.lang_combo.addItem(lang, lang)

        # Preselect the default voice's language, if we can find it.
        default = next((v for v in self._all_voices if v.id == self._default_voice), None)
        if default:
            idx = self.lang_combo.findData(default.language)
            if idx >= 0:
                self.lang_combo.setCurrentIndex(idx)
        self.lang_combo.blockSignals(False)

        has_filters = bool(self._all_voices)
        self.lang_combo.setEnabled(has_filters)
        self.gender_combo.setEnabled(has_filters and any(v.gender for v in self._all_voices))

    def set_engine(self, engine_name: str, default_voice: str = None) -> None:
        """Switch to another engine's voice catalogue."""
        self._engine = engine_name
        self._all_voices = gv.load_voices(engine_name)
        if default_voice:
            self._default_voice = default_voice
        elif self._all_voices:
            self._default_voice = self._all_voices[0].id
        self._reload_filters()
        self._repopulate()

    def _repopulate(self) -> None:
        if not self._all_voices:
            return
        lang = self.lang_combo.currentData()
        gender = self.gender_combo.currentText()
        gender = None if gender == "All" else gender
        matches = gv.filter_voices(self._all_voices, lang, gender)

        previous = self.current_voice()
        self.voice_combo.blockSignals(True)
        self.voice_combo.clear()
        for v in matches:
            self.voice_combo.addItem(gv.display(v), v.id)
        # Try to keep the prior selection; otherwise prefer the default voice.
        for target in (previous, self._default_voice):
            idx = self.voice_combo.findData(target)
            if idx >= 0:
                self.voice_combo.setCurrentIndex(idx)
                break
        self.voice_combo.blockSignals(False)

    def current_voice(self) -> str:
        data = self.voice_combo.currentData()
        if data:
            return data
        # Editable fallback path.
        return self.voice_combo.currentText().strip() or self._default_voice


class SettingsDialog(QDialog):
    """Modal configuration dialog: metadata + output/visibility options.

    Owns the settings widgets; the ConvertTab reads their values in gather().
    A single persistent instance is reused, so values are retained between opens.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Conversion settings")
        self.setModal(True)
        self.setMinimumWidth(480)

        # --- Metadata ---
        self.title_edit = QLineEdit()
        self.author_edit = QLineEdit()
        self.cover_edit = QLineEdit()
        cover_browse = QPushButton("Browse…")
        cover_browse.clicked.connect(self._pick_cover)
        cover_row = QHBoxLayout()
        cover_row.setContentsMargins(0, 0, 0, 0)
        cover_row.addWidget(self.cover_edit, 1)
        cover_row.addWidget(cover_browse)

        meta_form = QFormLayout()
        meta_form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        meta_form.setVerticalSpacing(10)
        meta_form.addRow("Title:", self.title_edit)
        meta_form.addRow("Author:", self.author_edit)
        meta_form.addRow("Cover image:", cover_row)

        # --- Extraction (PDF-oriented; page range belongs here, not with metadata) ---
        self.first_page = QSpinBox()
        self.first_page.setRange(0, 99999)
        self.last_page = QSpinBox()
        self.last_page.setRange(0, 99999)
        self.last_page.setValue(9999)
        page_row = QHBoxLayout()
        page_row.setContentsMargins(0, 0, 0, 0)
        page_row.addWidget(QLabel("First:"))
        page_row.addWidget(self.first_page)
        page_row.addWidget(QLabel("Last:"))
        page_row.addWidget(self.last_page)
        page_row.addStretch(1)

        self.force_ocr = QCheckBox("Always OCR pages")
        self.force_ocr.setToolTip(
            "Ignore the PDF's own text layer and read the pages as images. For "
            "scanned books, or ones whose text layer is garbled. Needs Tesseract "
            "installed (brew install tesseract)."
        )
        self.use_docling = QCheckBox("Use Docling to extract (slower, better layout)")
        docling_installed = find_spec("docling") is not None
        self.use_docling.setEnabled(docling_installed)
        self.use_docling.setToolTip(
            "For documents the fast path mangles."
            if docling_installed
            else "Not installed — run: pip install docling"
        )

        extract_form = QFormLayout()
        extract_form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        extract_form.setVerticalSpacing(10)
        extract_form.addRow("PDF page range:", page_row)
        extract_form.addRow("", self.force_ocr)
        extract_form.addRow("", self.use_docling)

        # --- Narration ---
        # Built from the backend so a normalizer that cannot run is disabled here
        # rather than silently falling back to the rules pass for every chunk.
        self.normalizer = QComboBox()
        self._normalizer_reasons: dict[str, str] = {}
        for normalizer, ok, reason in available_normalizers():
            self.normalizer.addItem(normalizer.label if ok else f"{normalizer.label} — unavailable", normalizer.name)
            row = self.normalizer.count() - 1
            self.normalizer.setItemData(row, reason or normalizer.label, Qt.ToolTipRole)
            self._normalizer_reasons[normalizer.name] = reason
            if not ok:
                self.normalizer.model().item(row).setEnabled(False)
        idx = self.normalizer.findData(ec.NORMALIZER)
        if idx >= 0 and not self._normalizer_reasons.get(ec.NORMALIZER):
            self.normalizer.setCurrentIndex(idx)
        else:
            self.normalizer.setCurrentIndex(max(0, self.normalizer.findData("off")))
        self.normalizer.setToolTip(
            "Optional: have a language model expand abbreviations, numbers and "
            "symbols into spoken words. Guarded so it cannot rewrite your prose."
        )
        # A QComboBox's minimumSizeHint follows its longest item, and "Gemini (needs
        # GEMINI_API_KEY) — unavailable" is long enough to starve QFormLayout's label
        # column to zero width — silently hiding this row's label. Capping the
        # contents length keeps the label visible; the full text still shows in the
        # popup. (Same fix as the voice combo, for the same reason.)
        self.normalizer.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.normalizer.setMinimumContentsLength(24)
        norm_row = QHBoxLayout()
        norm_row.setContentsMargins(0, 0, 0, 0)
        norm_row.addWidget(self.normalizer, 1)

        # --- Output & visibility ---
        self.save_text = QCheckBox("Save the narrated text (.txt)")
        # Kept short so the label fits the dialog's width; the caveat is a tooltip.
        self.write_transcript = QCheckBox("Save a timed transcript (.srt)")
        self.write_transcript.setToolTip(
            "Only the Edge engine reports word timings, so this has no effect on the others."
        )
        self.resume = QCheckBox("Reuse chunks from an interrupted run")
        self.resume.setChecked(True)
        self.resume.setToolTip(
            "On by default: a re-run skips passages already synthesized. Untick to "
            "start the whole book again."
        )
        self.cache = QCheckBox("Reuse narration across conversions")
        self.cache.setToolTip("Keep a local audio cache for repeated passages. Uses additional disk space.")
        self.verbosity = QComboBox()
        self.verbosity.addItem("Info", logging.INFO)
        self.verbosity.addItem("Errors only", logging.ERROR)
        self.verbosity.addItem("Debug", logging.DEBUG)
        verb_row = QHBoxLayout()
        verb_row.setContentsMargins(0, 0, 0, 0)
        verb_row.addWidget(self.verbosity)
        verb_row.addStretch(1)

        # Appearance: Material-teal light theme, Nord dark theme, or follow the OS.
        # Applied immediately and persisted (QSettings), so it survives restarts.
        self.appearance = QComboBox()
        self.appearance.addItem("Follow system", "system")
        self.appearance.addItem("Light — Material teal", "light")
        self.appearance.addItem("Dark — Nord", "dark")
        idx = self.appearance.findData(gstyle.saved_mode())
        if idx >= 0:
            self.appearance.setCurrentIndex(idx)
        self.appearance.currentIndexChanged.connect(self._apply_appearance)
        appear_row = QHBoxLayout()
        appear_row.setContentsMargins(0, 0, 0, 0)
        appear_row.addWidget(self.appearance)
        appear_row.addStretch(1)

        vis_form = QFormLayout()
        vis_form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        vis_form.setVerticalSpacing(10)
        vis_form.addRow("", self.save_text)
        vis_form.addRow("", self.write_transcript)
        vis_form.addRow("", self.resume)
        vis_form.addRow("", self.cache)
        vis_form.addRow("Output verbosity:", verb_row)
        vis_form.addRow("Appearance:", appear_row)

        norm_form = QFormLayout()
        norm_form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        norm_form.setVerticalSpacing(10)
        norm_form.addRow("Text normalization:", norm_row)
        self.preset = QComboBox()
        for preset in PRESETS:
            self.preset.addItem(preset.title(), preset)
        self.preset.setToolTip("Apply a pacing and text preparation preset. You can adjust the speed afterward.")
        norm_form.addRow("Narration preset:", self.preset)
        self.book_lexicon = QPushButton("This book…")
        self.global_lexicon = QPushButton("All books…")
        lexicons = QHBoxLayout()
        lexicons.addWidget(self.book_lexicon)
        lexicons.addWidget(self.global_lexicon)
        lexicons.addStretch()
        norm_form.addRow("Pronunciations:", lexicons)

        def heading(text: str) -> QLabel:
            label = QLabel(text)
            label.setObjectName("sectionHeading")
            return label

        meta_heading = heading("Metadata")
        extract_heading = heading("Extraction")
        norm_heading = heading("Narration")
        vis_heading = heading("Output & visibility")

        done = QPushButton("Done")
        done.setObjectName("primary")
        done.setDefault(True)
        done.clicked.connect(self.accept)
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_row.addWidget(done)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)
        layout.addWidget(meta_heading)
        layout.addLayout(meta_form)
        layout.addSpacing(6)
        layout.addWidget(extract_heading)
        layout.addLayout(extract_form)
        layout.addSpacing(6)
        layout.addWidget(norm_heading)
        layout.addLayout(norm_form)
        layout.addSpacing(6)
        layout.addWidget(vis_heading)
        layout.addLayout(vis_form)
        layout.addSpacing(6)
        layout.addLayout(btn_row)

    def _pick_cover(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Select cover image", "", "Images (*.jpg *.jpeg *.png);;All files (*)"
        )
        if path:
            self.cover_edit.setText(path)

    def _apply_appearance(self) -> None:
        gstyle.set_theme_mode(QApplication.instance(), self.appearance.currentData())


class GutenbergDialog(QDialog):
    """Search Project Gutenberg and download a book to convert.

    Search and download both run on worker threads — the catalogue is a network
    call, and a book is a few hundred kilobytes — so the dialog never blocks.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Find a book on Project Gutenberg")
        self.setModal(True)
        self.setMinimumSize(620, 460)

        self.result_book = None  # set to a DownloadedBook on success
        self._books: list = []
        self._search_worker = None
        self._download_worker = None

        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("Title, e.g. Meditations")
        self.title_edit.returnPressed.connect(self._search)
        self.author_edit = QLineEdit()
        self.author_edit.setPlaceholderText("Author (optional)")
        self.author_edit.returnPressed.connect(self._search)

        self.search_btn = QPushButton("Search")
        self.search_btn.clicked.connect(self._search)

        self.prefer_combo = QComboBox()
        self.prefer_combo.addItem("EPUB — keeps chapter structure", "epub")
        self.prefer_combo.addItem("Plain text", "text")

        # Gutenberg's catalogue is mostly English, but far from only.
        self.language_combo = QComboBox()
        self.language_combo.addItem("Any language", "")
        for label, code in CATALOGUE_LANGUAGES:
            self.language_combo.addItem(label, code)
        english = self.language_combo.findData("en")
        if english >= 0:
            self.language_combo.setCurrentIndex(english)

        edition_row = QHBoxLayout()
        edition_row.setContentsMargins(0, 0, 0, 0)
        edition_row.addWidget(self.prefer_combo, 1)
        edition_row.addWidget(self.language_combo)

        # The audio filename comes from this, not from the cache filename
        # (which looks like pg2680_meditations.epub).
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Filled in from the book you pick — edit if you like")
        self.name_edit.textEdited.connect(lambda: setattr(self, "_name_is_auto", False))
        self._name_is_auto = True

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        form.setVerticalSpacing(10)
        form.addRow("Title:", self._row(self.title_edit, self.search_btn))
        form.addRow("Author:", self.author_edit)
        form.addRow("Edition:", edition_row)
        form.addRow("Name:", self.name_edit)

        self.results_list = QListWidget()
        self.results_list.setAlternatingRowColors(True)
        # Gutenberg titles run long; wrap them instead of scrolling sideways.
        self.results_list.setWordWrap(True)
        self.results_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.results_list.itemSelectionChanged.connect(self._sync_buttons)
        self.results_list.itemDoubleClicked.connect(self._download)

        self.status = QLabel("Public-domain books, free to download.")
        self.status.setWordWrap(True)

        # No ampersand: QPushButton would read it as a mnemonic accelerator.
        self.download_btn = QPushButton("Download and use")
        self.download_btn.setObjectName("primary")
        self.download_btn.setEnabled(False)
        self.download_btn.clicked.connect(self._download)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(self.download_btn)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)
        layout.addLayout(form)
        results_heading = QLabel("Matches")
        results_heading.setObjectName("sectionHeading")
        layout.addWidget(results_heading)
        layout.addWidget(self.results_list, 1)
        layout.addWidget(self.status)
        layout.addLayout(buttons)

    @staticmethod
    def _row(field, button) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(field, 1)
        row.addWidget(button)
        return row

    def _busy(self, busy: bool, message: str = "") -> None:
        self.search_btn.setEnabled(not busy)
        self.results_list.setEnabled(not busy)
        self.download_btn.setEnabled(not busy and self.results_list.currentRow() >= 0)
        if message:
            self.status.setText(message)

    def _sync_buttons(self) -> None:
        row = self.results_list.currentRow()
        self.download_btn.setEnabled(row >= 0)
        # Suggest a name from the highlighted book until the user types their own.
        if self._name_is_auto and 0 <= row < len(self._books):
            self.name_edit.setText(gs.slugify(self._books[row].title))

    # -- search ------------------------------------------------------------- #
    def _search(self) -> None:
        title = self.title_edit.text().strip()
        author = self.author_edit.text().strip()
        if not title and not author:
            self.status.setText("Type a title (or an author) to search for.")
            return

        self.results_list.clear()
        self._books = []
        self._busy(True, "Searching Project Gutenberg…")

        self._search_worker = GutenbergSearchWorker(title, author, self.language_combo.currentData())
        self._search_worker.results.connect(self._on_results)
        self._search_worker.failed.connect(self._on_failed)
        self._search_worker.start()

    _MAX_LABEL = 110

    def _on_results(self, books: list) -> None:
        self._books = books
        for book in books:
            # A few catalogue titles are paragraph-length; keep one row from
            # filling the pane, with the whole thing in the tooltip.
            label = book.label
            if len(label) > self._MAX_LABEL:
                label = label[: self._MAX_LABEL - 1].rstrip() + "…"
            item = QListWidgetItem(label)
            item.setToolTip(
                f"{book.title}\n{book.author}\n\n"
                f"Formats: {', '.join(book.available_formats())}\n"
                f"Languages: {', '.join(book.languages)}"
            )
            self.results_list.addItem(item)
        if books:
            self.results_list.setCurrentRow(0)
            self._busy(False, f"{len(books)} match(es). Pick one, or refine the search.")
        else:
            self._busy(False, "Nothing matched. Try fewer words, or clear the author.")

    # -- download ----------------------------------------------------------- #
    def _download(self) -> None:
        row = self.results_list.currentRow()
        if row < 0 or row >= len(self._books):
            return
        book = self._books[row]
        self._busy(True, f"Downloading '{book.title}'…")

        self._download_worker = GutenbergDownloadWorker(book, self.prefer_combo.currentData())
        self._download_worker.downloaded.connect(self._on_downloaded)
        self._download_worker.message.connect(self.status.setText)
        self._download_worker.failed.connect(self._on_failed)
        self._download_worker.start()

    def _on_downloaded(self, downloaded) -> None:
        self.result_book = downloaded
        self.accept()

    def _on_failed(self, message: str) -> None:
        self._busy(False)
        self.status.setText(message)
        QMessageBox.warning(self, "Project Gutenberg", message)


class ResearchDialog(QDialog):
    """Ask Gemini Deep Research a question and narrate the report.

    A run takes 2–15 minutes, which is far too long for a spinner, so this shows
    live progress (search count and elapsed time) and can be cancelled.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Research a topic with Gemini")
        self.setModal(True)
        self.setMinimumSize(640, 460)

        self.result_research = None  # set to a ResearchResult on success
        self._worker = None

        self.topic_edit = QPlainTextEdit()
        self.topic_edit.setPlaceholderText(
            "What should it research? e.g. the history of the marine chronometer and "
            "its effect on navigation"
        )
        self.topic_edit.setMinimumHeight(90)
        self.topic_edit.textChanged.connect(self._suggest_name)

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Used for the audio filename and title")
        self.name_edit.textEdited.connect(self._name_touched)
        self._name_is_auto = True

        self.agent_combo = QComboBox()
        self.agent_combo.addItem("Standard — a few minutes", "standard")
        self.agent_combo.addItem("Max — many more searches, slower", "max")
        self.agent_combo.addItem("Pro", "pro")
        idx = self.agent_combo.findData(ec.RESEARCH_AGENT)
        if idx >= 0:
            self.agent_combo.setCurrentIndex(idx)

        self.keep_check = QCheckBox("Keep the report and its citations in the project")
        self.keep_check.setChecked(True)
        self.keep_check.setToolTip(
            "Writes <name>.md and <name>.notes.md into resources/research/ "
            "(gitignored). Otherwise a temporary directory is used."
        )

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        form.setVerticalSpacing(10)
        form.addRow("Topic:", self.topic_edit)
        form.addRow("Name:", self.name_edit)
        form.addRow("Depth:", self.agent_combo)
        form.addRow("", self.keep_check)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(500)
        self.log_view.setPlaceholderText("Progress will appear here once research starts…")
        mono = QFont()
        mono.setStyleHint(QFont.Monospace)
        mono.setFamily("Menlo")
        self.log_view.setFont(mono)
        self.log_view.setMinimumHeight(QFontMetrics(mono).lineSpacing() * 4 + 14)

        self.status = QLabel("Deep Research plans, searches the web and writes a cited report.")
        self.status.setWordWrap(True)

        self.start_btn = QPushButton("Start research")
        self.start_btn.setObjectName("primary")
        self.start_btn.setDefault(True)
        self.start_btn.clicked.connect(self._start)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self._cancel)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.start_btn)

        heading = QLabel("Progress")
        heading.setObjectName("sectionHeading")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)
        layout.addLayout(form)
        layout.addWidget(heading)
        layout.addWidget(self.log_view, 1)
        layout.addWidget(self.status)
        layout.addLayout(buttons)

    # -- name suggestion ---------------------------------------------------- #
    def _name_touched(self) -> None:
        self._name_is_auto = not self.name_edit.text().strip()

    def _suggest_name(self) -> None:
        """Pre-fill the name from the topic, until the user types their own."""
        if self._name_is_auto:
            self.name_edit.setText(gs.slugify(self.topic_edit.toPlainText()))

    # -- running ------------------------------------------------------------ #
    def _running(self, running: bool) -> None:
        self.start_btn.setEnabled(not running)
        self.topic_edit.setReadOnly(running)
        self.name_edit.setReadOnly(running)
        self.agent_combo.setEnabled(not running)
        self.keep_check.setEnabled(not running)
        self.cancel_btn.setText("Stop" if running else "Cancel")

    def _start(self) -> None:
        topic = self.topic_edit.toPlainText().strip()
        name = self.name_edit.text().strip()
        if not topic:
            self.status.setText("Please describe what to research.")
            return
        if not name:
            self.status.setText("Please give this a name — it names the audio file.")
            return

        from echo_app.research import DeepResearcher

        ok, reason = DeepResearcher().is_available()
        if not ok:
            self.status.setText(reason)
            QMessageBox.warning(self, "Deep Research", reason)
            return

        self.log_view.clear()
        self._running(True)
        self.status.setText("Researching… this takes 2–15 minutes. You can stop it.")

        self._worker = ResearchWorker(topic, name, self.agent_combo.currentData(),
                                      self.keep_check.isChecked())
        self._worker.message.connect(self.log_view.appendPlainText)
        self._worker.finished_ok.connect(self._done)
        self._worker.failed.connect(self._failed)
        self._worker.start()

    def _cancel(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self.log_view.appendPlainText("Stopping…")
            self._worker.cancel()
            self._running(False)
            self.status.setText("Stopped.")
            return
        self.reject()

    def _done(self, result) -> None:
        self.result_research = result
        self.accept()

    def _failed(self, message: str) -> None:
        self._running(False)
        self.status.setText(message)
        QMessageBox.warning(self, "Deep Research", message)


class QueueDialog(QDialog):
    """What is converting now, and what waits behind it.

    Bound to a :class:`~gui.jobs.ConversionQueue` and refreshed on its
    ``changed`` signal, so the list stays live while jobs finish and start
    behind the (modal) dialog.
    """

    def __init__(self, queue: ConversionQueue, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Conversion queue")
        self.setModal(True)
        self.setMinimumSize(520, 360)
        self._queue = queue

        self.current_label = QLabel()
        self.current_label.setWordWrap(True)

        self.pending_list = QListWidget()
        self.pending_list.setAlternatingRowColors(True)
        self.pending_list.setWordWrap(True)
        self.pending_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.pending_list.itemSelectionChanged.connect(self._sync_buttons)

        self.remove_btn = QPushButton("Remove selected")
        self.remove_btn.clicked.connect(self._remove_selected)
        self.clear_btn = QPushButton("Clear queue")
        self.clear_btn.clicked.connect(self._queue.clear_pending)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("primary")
        close_btn.setDefault(True)
        close_btn.clicked.connect(self.accept)

        buttons = QHBoxLayout()
        buttons.addWidget(self.remove_btn)
        buttons.addWidget(self.clear_btn)
        buttons.addStretch(1)
        buttons.addWidget(close_btn)

        now_heading = QLabel("Now converting")
        now_heading.setObjectName("sectionHeading")
        self.waiting_heading = QLabel("Waiting")
        self.waiting_heading.setObjectName("sectionHeading")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)
        layout.addWidget(now_heading)
        layout.addWidget(self.current_label)
        layout.addWidget(self.waiting_heading)
        layout.addWidget(self.pending_list, 1)
        layout.addLayout(buttons)

        self._queue.changed.connect(self._refresh)
        self._refresh()

    def _refresh(self) -> None:
        current = self._queue.current
        if current is not None:
            self.current_label.setText(f"{current.name}\n{current.detail}")
        else:
            self.current_label.setText("Nothing is converting.")

        pending = self._queue.pending
        self.waiting_heading.setText(f"Waiting ({len(pending)})" if pending else "Waiting")
        self.pending_list.clear()
        for i, job in enumerate(pending, start=1):
            item = QListWidgetItem(f"{i}. {job.name}")
            item.setToolTip(job.detail)
            self.pending_list.addItem(item)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.remove_btn.setEnabled(self.pending_list.currentRow() >= 0)
        self.clear_btn.setEnabled(len(self._queue) > 0)

    def _remove_selected(self) -> None:
        row = self.pending_list.currentRow()
        if row >= 0:
            self._queue.remove(row)


class FitScrollArea(QScrollArea):
    """A scroll area whose size hint tracks its content.

    Plain QScrollArea reports a fixed default hint, which would force the tab
    pane to a size unrelated to its content (leaving a big empty gap). Reporting
    the inner widget's hint lets the pane hug its content, while a small minimum
    hint still allows it to shrink and scroll when the window is short.
    """

    def sizeHint(self):
        inner = self.widget()
        if inner is not None:
            fw = self.frameWidth() * 2
            hint = inner.sizeHint()
            return QSize(hint.width() + fw, hint.height() + fw)
        return super().sizeHint()


# --------------------------------------------------------------------------- #
# Convert File tab
# --------------------------------------------------------------------------- #
class ConvertTab(QWidget):
    def __init__(self, parent=None, state: QSettings | None = None, cache_dir: Path | None = None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._state = state
        self._cache_dir = cache_dir

        # The chosen source. The input field describes it; this holds the truth.
        self._source: gs.SourceSelection | None = None
        self._suggested_meta: dict[str, str] = {}
        self._lexicon: dict[str, str] = {}
        self._reviewed = None
        self._reviewed_for = None
        self._review_stale = False

        self.input_edit = QLineEdit()
        self.input_edit.setReadOnly(True)
        self.input_edit.setPlaceholderText("Drop a document here or browse for a file")

        self.source_type = QComboBox()
        self.source_type.setAccessibleName("Source type")
        self.source_type.addItem("File", gs.FILE)
        self.source_type.addItem("Project Gutenberg", gs.GUTENBERG)
        self.source_type.addItem("Deep Research", gs.RESEARCH)
        self.source_btn = QPushButton("Browse…")
        self.source_type.currentIndexChanged.connect(self._source_type_changed)
        self.source_btn.clicked.connect(self._choose_source)

        input_row = QHBoxLayout()
        input_row.setSpacing(8)
        input_row.setContentsMargins(0, 0, 0, 0)
        input_row.addWidget(self.input_edit, 1)
        self.review_btn = QPushButton("Review text…")
        self.review_btn.setToolTip("Edit the text Echo will read and choose chapters. The source stays unchanged.")
        self.review_btn.hide()
        input_row.addWidget(self.review_btn)
        input_row.addWidget(self.source_btn)

        # Engine choices come from the backend registry; unavailable ones stay
        # visible but disabled, with the reason in their tooltip.
        self.engine_combo = QComboBox()
        self._engine_choices = gv.engine_choices()
        for choice in self._engine_choices:
            self.engine_combo.addItem(choice.display, choice.name)
            row = self.engine_combo.count() - 1
            self.engine_combo.setItemData(row, choice.reason or choice.label, Qt.ToolTipRole)
            if not choice.available:
                model = self.engine_combo.model()
                model.item(row).setEnabled(False)
        start = self.engine_combo.findData(ec.DEFAULT_ENGINE)
        first_available = next((c.name for c in self._engine_choices if c.available), None)
        if start >= 0:
            self.engine_combo.setCurrentIndex(start)
        elif first_available:
            self.engine_combo.setCurrentIndex(self.engine_combo.findData(first_available))
        self.engine_combo.currentIndexChanged.connect(self._on_engine_changed)

        from echo_app.core import default_voice, get_engine

        engine_name = self.current_engine()
        self.voice_picker = VoicePicker(default_voice(get_engine(engine_name)), engine=engine_name)
        self.speed = SpeedControl(float(ec.DEFAULT_SPEED))

        self.format_combo = QComboBox()
        for fmt in FORMATS:
            self.format_combo.addItem(FORMAT_BLURBS.get(fmt, fmt.upper()), fmt)
        fmt_idx = self.format_combo.findData(ec.DEFAULT_FORMAT)
        if fmt_idx >= 0:
            self.format_combo.setCurrentIndex(fmt_idx)
        self.format_combo.currentIndexChanged.connect(self._sync_output_suffix)

        self.output_edit = QLineEdit()
        self.output_edit.setPlaceholderText("Choose a source to suggest an output file")
        self.output_browse = QPushButton("Browse…")
        self.output_browse.clicked.connect(self._pick_output)
        output_row = self._row(self.output_edit, self.output_browse)
        output_row.setSpacing(8)

        # A grid (rather than a form) so the "Voice:" label can span and center
        # against the two-row voice picker instead of top-aligning on its filters.
        form = QGridLayout()
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(12)
        form.setColumnStretch(1, 1)
        r = 0
        form.addWidget(QLabel("Source type:"), r, 0)
        form.addWidget(self.source_type, r, 1)
        r += 1
        form.addWidget(QLabel("Source:"), r, 0, Qt.AlignLeft | Qt.AlignVCenter)
        form.addLayout(input_row, r, 1)
        r += 1
        form.addWidget(QLabel("Narrator:"), r, 0, Qt.AlignLeft | Qt.AlignVCenter)
        form.addWidget(self.voice_picker, r, 1)
        r += 1
        engine_options = self.voice_picker.filters_btn
        engine_options.toggled.connect(self.engine_combo.setVisible)
        self.engine_combo.setAccessibleName("TTS engine")
        self.engine_combo.hide()
        self.compare_btn = QPushButton("Compare voices…")
        self.compare_btn.hide()
        engine_options.toggled.connect(self.compare_btn.setVisible)
        self.voice_picker.layout().addLayout(self._row(self.engine_combo, self.compare_btn), 3, 0, 1, 5)

        def describe_engine():
            mode = "Online · sends text to Microsoft" if self.current_engine() == "edge" else "Local"
            engine_options.setText(f"Engine and voice filters · {mode}")

        self.engine_combo.currentIndexChanged.connect(describe_engine)
        describe_engine()
        if start >= 0 and not self.engine_combo.model().item(start).isEnabled():
            engine_options.setChecked(True)
        form.addWidget(QLabel("Speed:"), r, 0, Qt.AlignLeft | Qt.AlignVCenter)
        form.addWidget(self.speed, r, 1)
        r += 1
        form.addWidget(QLabel("Format:"), r, 0, Qt.AlignLeft | Qt.AlignVCenter)
        form.addWidget(self.format_combo, r, 1)
        r += 1
        form.addWidget(QLabel("Output file:"), r, 0, Qt.AlignLeft | Qt.AlignVCenter)
        form.addLayout(output_row, r, 1)

        # Advanced settings live in a modal dialog opened by the status-bar gear.
        self.settings = SettingsDialog(self)
        self.settings.cache.setEnabled(cache_dir is not None)
        self.settings.preset.currentIndexChanged.connect(
            lambda: self.speed.set_value(preset_speed(self.settings.preset.currentData()))
        )
        self.settings.book_lexicon.clicked.connect(self._edit_book_lexicon)
        self.settings.book_lexicon.setEnabled(False)
        self.settings.global_lexicon.clicked.connect(self._edit_global_lexicon)

        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.hide()
        self.convert_btn = QPushButton("Create audiobook")
        self.convert_btn.setObjectName("primary")  # accent-styled primary action
        self.convert_btn.setDefault(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addLayout(form)
        layout.addWidget(self.summary)
        layout.addStretch(1)
        self._load_preferences()

    def _book_dictionary(self) -> Path | None:
        if self._cache_dir is None or self._source is None:
            return None
        key = hashlib.sha256(str(self._source.path.resolve()).encode()).hexdigest()
        return self._cache_dir.parent / "pronunciations" / f"{key}.json"

    def _edit_book_lexicon(self) -> None:
        edited = edit_pronunciations(self.settings, self._lexicon, "Pronunciations for this book")
        if edited is not None:
            if path := self._book_dictionary():
                try:
                    if edited:
                        write_private_json(path, edited)
                    else:
                        path.unlink(missing_ok=True)
                except OSError as exc:
                    QMessageBox.warning(self.settings, "Couldn’t save book pronunciations", str(exc))
                    return
            self._lexicon = edited

    def _edit_global_lexicon(self) -> None:
        try:
            original = load_lexicon()
            edited = edit_pronunciations(self.settings, original, "Pronunciations for all books")
            if edited is not None:
                write_private_json(global_lexicon_path(), edited)
                self._review_stale = True
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self.settings, "Couldn't edit pronunciations", str(exc))

    def reset_review(self) -> None:
        self._reviewed = self._reviewed_for = None
        self._review_stale = False
        self.summary.hide()

    def matches_review(self, params: dict) -> bool:
        return self._reviewed is not None and not self._review_stale and params == self._reviewed_for

    def remember_review(self, prepared, params: dict) -> None:
        self._reviewed_for = params
        self._reviewed = deepcopy(prepared)
        self._review_stale = False
        title = " · ".join(filter(None, (prepared.title, prepared.author)))
        chapters = len(prepared.chapters)
        minutes = round(prepared.duration_seconds(self.speed.value()) / 60)
        info = f"{chapters} chapter{'s' if chapters != 1 else ''} · {prepared.word_count:,} words · ~{minutes} min"
        self.summary.setText(f"{title}\n{info}" if title else info)
        self.summary.show()

    def confirm_reprepare(self) -> bool:
        if self._reviewed is None:
            return True
        proceed = QMessageBox.question(
            self, "Narration settings changed",
            "Reprepare the narration with these settings? This discards your reviewed text and chapter selection.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if proceed == QMessageBox.StandardButton.Yes:
            self.reset_review()
            return True
        return False

    def _load_preferences(self) -> None:
        if self._state is None:
            return
        engine = self._state.value("conversion/engine", "", type=str)
        row = self.engine_combo.findData(engine)
        if row >= 0 and self.engine_combo.model().item(row).isEnabled():
            self.engine_combo.setCurrentIndex(row)
        if voice := self._state.value(f"conversion/voices/{self.current_engine()}", "", type=str):
            self.voice_picker.select_voice(voice)
        row = self.settings.preset.findData(self._state.value("conversion/preset", "natural", type=str))
        self.settings.preset.setCurrentIndex(max(0, row))
        self.settings.cache.setChecked(self._state.value("conversion/cache", False, type=bool))
        self.speed.set_value(self._state.value("conversion/speed", float(ec.DEFAULT_SPEED), type=float))
        row = self.format_combo.findData(self._state.value("conversion/format", "", type=str))
        if row >= 0:
            self.format_combo.setCurrentIndex(row)

    def save_preferences(self) -> None:
        if self._state is None:
            return
        self._state.setValue("conversion/engine", self.current_engine())
        self._state.setValue(f"conversion/voices/{self.current_engine()}", self.voice_picker.current_voice())
        self._state.setValue("conversion/speed", self.speed.value())
        self._state.setValue("conversion/format", self.current_format())
        self._state.setValue("conversion/preset", self.settings.preset.currentData())
        self._state.setValue("conversion/cache", self.settings.cache.isChecked())

    @staticmethod
    def _dropped_source(event) -> Path | None:
        urls = event.mimeData().urls()
        if len(urls) != 1 or not urls[0].isLocalFile():
            return None
        path = Path(urls[0].toLocalFile())
        return path if path.suffix.lower() in SUPPORTED_SUFFIXES and path.is_file() else None

    def dragEnterEvent(self, event) -> None:
        if self._dropped_source(event) is not None:
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        if path := self._dropped_source(event):
            self._set_source(gs.SourceSelection.from_file(path))
            event.acceptProposedAction()

    def open_settings(self) -> None:
        """Show the modal configuration dialog."""
        self.settings.exec()

    @staticmethod
    def _row(field, button=None) -> QHBoxLayout:
        """Zero-margin row: a stretching field + optional trailing button.

        Zeroing the margins keeps the row the same height as its label so the
        form label centers vertically against the field instead of top-aligning.
        """
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(field, 1)
        if button is not None:
            row.addWidget(button)
        return row

    def _choose_source(self) -> None:
        pick = {gs.FILE: self._pick_input, gs.GUTENBERG: self._pick_gutenberg, gs.RESEARCH: self._pick_research}
        pick[self.source_type.currentData()]()

    def _source_type_changed(self) -> None:
        kind = self.source_type.currentData()
        if self._source and self._source.kind != kind:
            if self._reviewed and QMessageBox.question(
                self, "Change source type?", "Changing the source discards your reviewed text and chapter selection.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) != QMessageBox.Yes:
                self.source_type.setCurrentIndex(self.source_type.findData(self._source.kind))
                return
            self._source = None
            self._lexicon = {}
            self.reset_review()
            self.review_btn.hide()
            self.settings.book_lexicon.setEnabled(False)
            self.input_edit.clear()
            self.input_edit.setToolTip("")
            self.output_edit.clear()
            for key, field in (("title", self.settings.title_edit), ("author", self.settings.author_edit),
                               ("image_path", self.settings.cover_edit)):
                if field.text() == self._suggested_meta.get(key):
                    field.clear()
            self._suggested_meta.clear()
        label, hint = {
            gs.FILE: ("Browse…", "Drop a document here or browse for a file"),
            gs.GUTENBERG: ("Search…", "Find a public-domain book by title or author"),
            gs.RESEARCH: ("Research…", "Choose a topic for Gemini Deep Research"),
        }[kind]
        self.source_btn.setText(label)
        self.input_edit.setPlaceholderText(hint)

    def _set_source(self, source: gs.SourceSelection) -> None:
        """Adopt a chosen source: describe it, and rename the output after it."""
        self._source = source
        self.source_type.setCurrentIndex(self.source_type.findData(source.kind))
        self._lexicon = {}
        path = self._book_dictionary()
        if path and path.exists():
            try:
                mapping = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(mapping, dict) or not all(
                    isinstance(k, str) and isinstance(v, str) for k, v in mapping.items()
                ):
                    raise ValueError("Invalid book pronunciation dictionary.")
                self._lexicon = mapping
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "Couldn’t load book pronunciations", str(exc))
        self.review_btn.show()
        self.settings.book_lexicon.setEnabled(True)
        self.reset_review()
        self.input_edit.setText(source.path.name if source.kind == gs.FILE else source.display)
        # setText leaves the cursor at the end, which scrolls a long description so
        # only its tail is visible. The beginning is the useful part.
        self.input_edit.setCursorPosition(0)
        self.input_edit.setToolTip(f"{source.display}\n\nReads: {source.path}")
        self.output_edit.clear()  # any previous output name no longer fits
        self._autofill_output()

        # Fill metadata the source knows about, without overwriting anything typed.
        for key, field in (
            ("title", self.settings.title_edit), ("author", self.settings.author_edit),
            ("image_path", self.settings.cover_edit),
        ):
            if not field.text().strip() or field.text() == self._suggested_meta.get(key):
                value = str(source.meta.get(key) or "")
                field.setText(value)
                self._suggested_meta[key] = value

    def _pick_input(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Select input file", "", SUPPORTED_INPUTS)
        if not path:
            return
        self._set_source(gs.SourceSelection.from_file(path))

    def source_name(self) -> str:
        """The chosen source's display name — labels its job in the queue."""
        return self._source.name if self._source else ""

    def current_engine(self) -> str:
        return self.engine_combo.currentData() or ec.DEFAULT_ENGINE

    def current_format(self) -> str:
        return self.format_combo.currentData() or ec.DEFAULT_FORMAT

    def _on_engine_changed(self) -> None:
        """Repopulate the voice list for the newly chosen engine."""
        from echo_app.core import default_voice as app_default_voice
        from echo_app.core import get_engine

        engine_name = self.current_engine()
        try:
            default_voice = app_default_voice(get_engine(engine_name))
        except Exception:
            default_voice = None
        self.voice_picker.set_engine(engine_name, default_voice)
        if self._state is not None:
            if voice := self._state.value(f"conversion/voices/{engine_name}", "", type=str):
                self.voice_picker.select_voice(voice)

    def _sync_output_suffix(self) -> None:
        """Keep the output path's extension in step with the chosen format."""
        current = self.output_edit.text().strip()
        if current:
            self.output_edit.setText(str(Path(current).with_suffix(f".{self.current_format()}")))

    def _pick_gutenberg(self) -> None:
        """Search Project Gutenberg, then use the download as the source.

        The catalogue also gives us title, author and cover art, so ``_set_source``
        fills the metadata fields in — without overwriting anything already typed.
        """
        dialog = GutenbergDialog(self)
        if dialog.exec() != QDialog.Accepted or dialog.result_book is None:
            return
        self._set_source(
            gs.SourceSelection.from_gutenberg(
                dialog.result_book,
                name=dialog.name_edit.text(),
                language=dialog.language_combo.currentText(),
            )
        )

    def _pick_research(self) -> None:
        """Run Gemini Deep Research, then narrate the report it produced."""
        dialog = ResearchDialog(self)
        if dialog.exec() != QDialog.Accepted or dialog.result_research is None:
            return
        self._set_source(gs.SourceSelection.from_research(dialog.result_research))

    def _autofill_output(self) -> None:
        """Name the output after the source's name, not its filename.

        A Gutenberg cache file is called ``pg2680_meditations.epub`` and a research
        report lives in a temp directory, so the source's own name is the only sane
        basis for the audio filename.
        """
        if self._source is None or self.output_edit.text().strip():
            return  # respect a path the user already chose
        preferred = self._state.value("conversion/output_dir", "", type=str) if self._state is not None else ""
        directory = preferred or ec.OUTPUT_FOLDER
        out_dir = Path(directory) if directory else self._source.path.parent
        if self._source.kind != gs.FILE and not directory:
            # Don't drop an audiobook into a temp or cache directory.
            out_dir = Path.home() / "Audiobooks"
        self.output_edit.setText(str(out_dir / f"{self._source.name}.{self.current_format()}"))

    def _pick_output(self) -> None:
        start = self.output_edit.text() or (ec.OUTPUT_FOLDER or "")
        fmt = self.current_format()
        path, _ = QFileDialog.getSaveFileName(
            self, f"Save {fmt.upper()} as", start, f"{fmt.upper()} audio (*.{fmt})"
        )
        if path:
            self.output_edit.setText(str(Path(path).with_suffix(f".{fmt}")))
            if self._state is not None:
                self._state.setValue("conversion/output_dir", str(Path(path).parent))

    def gather(self) -> dict:
        """Validate and collect parameters for ``core.file_to_audio``.

        Raises ``ValueError`` with a user-facing message on invalid input.
        Advanced options are read from the (modal) settings dialog.
        """
        prepare = self.preparation_params()
        output_path = self.output_edit.text().strip()
        if not output_path:
            raise ValueError("Please choose where to save the audiobook.")
        output_path = str(Path(output_path).expanduser().with_suffix(f".{self.current_format()}"))

        engine_name = prepare["engine"]
        choice = next((c for c in self._engine_choices if c.name == engine_name), None)
        if choice is not None and not choice.available:
            raise ValueError(f"The {choice.label} engine needs setup first:\n\n{choice.reason}")

        s = self.settings
        # The source's own metadata sits underneath, so anything typed here wins.
        meta: dict = dict(self._source.meta)
        if s.title_edit.text().strip():
            meta["title"] = s.title_edit.text().strip()
        if s.author_edit.text().strip():
            meta["author"] = s.author_edit.text().strip()
        if s.cover_edit.text().strip():
            cover = s.cover_edit.text().strip()
            if not Path(cover).exists():
                raise ValueError(f"Cover image does not exist:\n{cover}")
            meta["image_path"] = cover
        elif meta.get("image_path") and not Path(meta["image_path"]).exists():
            meta.pop("image_path")  # a stale cached cover shouldn't fail the run

        return dict(
            **prepare,
            output_path=output_path,
            voice=self.voice_picker.current_voice(),
            speed=self.speed.value(),
            fmt=self.current_format(),
            meta=meta,
            save_text=s.save_text.isChecked(),
            write_transcript=s.write_transcript.isChecked(),
            resume=s.resume.isChecked(),
            log_level=s.verbosity.currentData(),
            cache_dir=str(self._cache_dir) if self._cache_dir is not None and s.cache.isChecked() else None,
            prepared=deepcopy(self._reviewed) if self.matches_review(prepare) else None,
        )

    def preparation_params(self) -> dict:
        if self._source is None:
            raise ValueError("Please choose a source first — a file, a Project Gutenberg book, or a Deep Research topic.")
        file_path = str(self._source.path)
        if not self._source.path.exists():
            raise ValueError(f"The chosen source is no longer on disk:\n{file_path}")
        s = self.settings
        normalizer_name = s.normalizer.currentData()
        if reason := s._normalizer_reasons.get(normalizer_name):
            raise ValueError(f"Text normalization is not available:\n\n{reason}")

        parser_configs = {
            "first_page": s.first_page.value(),
            "last_page": s.last_page.value(),
            "force_ocr": s.force_ocr.isChecked(),
            "use_docling": s.use_docling.isChecked(),
        }

        return dict(
            file_path=file_path,
            engine=self.current_engine(),
            normalizer=normalizer_name,
            parser_configs=parser_configs,
            preset=s.preset.currentData(),
            lexicon=dict(self._lexicon),
        )


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #
class MainWindow(QMainWindow):
    def __init__(self, state: QSettings | None = None, queue_path: Path | None = None):
        super().__init__()
        self.setWindowTitle("echo — text to audio")
        self.resize(780, 600)
        self.setMinimumSize(600, 460)
        self._worker = None  # keep a reference so the QThread isn't GC'd mid-run
        self._last_output = None  # most recent generated file, for the play button
        self._rendered = {}
        self._state = state
        self._queue_path = queue_path
        self._closing = False
        self._retry_current = False
        self._queue_paused = False
        self.queue = ConversionQueue(self)
        # Results of the batch being drained, reported once when the queue empties.
        self._batch: list[tuple[ConversionJob, bool, str]] = []

        self.convert_tab = ConvertTab(state=state, cache_dir=queue_path.parent / "narration-cache" if queue_path else None)
        # Wrap in a scroll area so a small window scrolls rather than compressing
        # the fields.
        convert_area = self._scrollable(self.convert_tab)

        # --- status row: the status bar, plus separate icon buttons beside it ---
        self.progress = QProgressBar()
        self.progress.setTextVisible(True)
        self.progress.setFixedHeight(18)
        self.progress.setMinimumWidth(160)
        self.progress.setMaximumWidth(240)
        self.progress.setVisible(False)  # only shown while a job is running

        self.status = QLabel("Ready")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        status_label = QLabel("Status:")
        status_label.setObjectName("sectionHeading")

        status_bar = QFrame()
        status_bar.setObjectName("statusbar")
        sb = QHBoxLayout(status_bar)
        sb.setContentsMargins(12, 6, 12, 6)
        sb.setSpacing(8)
        sb.addWidget(status_label)
        sb.addWidget(self.status, 1)
        sb.addWidget(self.progress)

        # Play button: reopen/play the most recently generated audiobook.
        self.play_btn = QToolButton()
        self.play_btn.setObjectName("iconbtn")
        self.play_btn.setText("♪")
        self.play_btn.setFixedSize(40, 34)
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.setToolTip("Play the generated audiobook")
        self.play_btn.setEnabled(False)  # enabled once a file has been produced
        self.play_btn.clicked.connect(self._play_last)

        # Settings gear: opens the modal configuration dialog.
        self.gear = QToolButton()
        self.gear.setObjectName("iconbtn")
        self.gear.setText("⚙")
        self.gear.setFixedSize(40, 34)
        self.gear.setCursor(Qt.PointingHandCursor)
        self.gear.setToolTip("Conversion settings")
        self.gear.clicked.connect(self.convert_tab.open_settings)

        # Queue button: a count of what's waiting; clicking shows the details.
        self.queue_btn = QToolButton()
        self.queue_btn.setObjectName("iconbtn")
        self.queue_btn.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.queue_btn.setFixedHeight(34)
        self.queue_btn.setMinimumWidth(40)
        self.queue_btn.setCursor(Qt.PointingHandCursor)
        self.queue_btn.clicked.connect(self._show_queue)
        self.queue_btn.setAccessibleName("Conversion queue")

        status_row = QHBoxLayout()
        status_row.setSpacing(8)
        status_row.addWidget(status_bar, 1)
        status_row.addWidget(self.queue_btn)
        status_row.addWidget(self.play_btn)
        status_row.addWidget(self.gear)

        # --- activity log, hidden until requested ---
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        self.log_view.setPlaceholderText("Process output will appear here…")
        mono = QFont()
        mono.setStyleHint(QFont.Monospace)
        mono.setFamily("Menlo")  # preferred on macOS; style hint covers other OSes
        self.log_view.setFont(mono)
        self.log_view.setMinimumHeight(QFontMetrics(mono).lineSpacing() * 4 + 14)

        output_card = QFrame()
        output_card.setObjectName("card")
        out_layout = QVBoxLayout(output_card)
        out_layout.setContentsMargins(12, 10, 12, 12)
        out_layout.setSpacing(6)
        out_heading = QLabel("Activity")
        out_heading.setObjectName("sectionHeading")
        out_layout.addWidget(out_heading)
        out_layout.addWidget(self.log_view, 1)
        output_card.hide()
        activity_btn = QToolButton()
        activity_btn.setText("Activity")
        activity_btn.setCheckable(True)
        activity_btn.setObjectName("disclosure")
        activity_btn.toggled.connect(output_card.setVisible)
        status_row.addWidget(activity_btn)

        self.convert_tab.review_btn.clicked.connect(self._review)
        self.convert_tab.compare_btn.clicked.connect(self._compare)
        self.start_queue_btn = QPushButton("Start queue")
        self.start_queue_btn.clicked.connect(self._start_waiting)
        self.pause_btn = QPushButton("Pause")
        self.pause_btn.clicked.connect(self._pause_conversion)
        self.pause_btn.hide()
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setToolTip("Stop this conversion. Completed chunks can be reused when you retry.")
        self.cancel_btn.clicked.connect(self._cancel_conversion)
        self.cancel_btn.hide()

        actions = QHBoxLayout()
        actions.addWidget(self.convert_tab.convert_btn, 1)
        actions.addWidget(self.start_queue_btn)
        actions.addWidget(self.pause_btn)
        actions.addWidget(self.cancel_btn)
        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(16, 16, 16, 16)
        outer.setSpacing(10)
        outer.addWidget(convert_area, 0)  # hugs its content (no filler gap)
        outer.addLayout(actions)
        outer.addLayout(status_row)
        outer.addWidget(output_card, 1)  # takes the slack; grows with the window
        self.setCentralWidget(central)

        # Wiring
        self.convert_tab.convert_btn.clicked.connect(self._on_convert)
        self.convert_tab.voice_picker.preview_btn.clicked.connect(
            lambda: self._preview(self.convert_tab.voice_picker, self.convert_tab.speed)
        )
        if self._queue_path is not None:
            try:
                self.queue.restore(self._queue_path)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                self.status.setText("Couldn't restore the saved conversion queue.")
                self._append_log(str(exc))
            if len(self.queue):
                self._queue_paused = True
                self.status.setText("Queued conversions restored.")
        self.queue.changed.connect(self._sync_queue_button)
        self.queue.changed.connect(self._persist_queue)
        self._sync_queue_button()

    # -- helpers ----------------------------------------------------------- #
    @staticmethod
    def _scrollable(widget: QWidget) -> QScrollArea:
        sa = FitScrollArea()  # size hint tracks content so the pane hugs it
        sa.setWidgetResizable(True)  # inner widget keeps its width, scrolls in y
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sa.setFrameShape(QFrame.NoFrame)
        sa.setWidget(widget)
        return sa

    def _append_log(self, line: str) -> None:
        self.log_view.appendPlainText(line)

    def _on_progress(self, event) -> None:
        if self.queue.current is None:
            return
        control = self._worker.control
        if control.cancelled or control.paused:
            return
        if event.stage == "synthesis":
            done = round(100 * event.completed_chars / max(1, event.total_chars))
            self.progress.setRange(0, 100)
            self.progress.setValue(done)
            chapter = (
                f"Chapter {event.chapter_index} of {event.chapter_count}"
                if event.chapter_index is not None else "Narrating"
            )
            eta = ""
            if event.eta_seconds is not None:
                eta = f" · ~{round(event.eta_seconds / 60)} min left" if event.eta_seconds >= 60 else " · <1 min left"
            seconds = event.audio_ms // 1000
            audio = f" · {seconds // 60}:{seconds % 60:02d} audio" if seconds else ""
            self.status.setText(f"{chapter}{audio}{eta}")
        elif event.stage in ("preparation", "assembly", "metadata"):
            self.progress.setRange(0, 0)
            self.status.setText({
                "preparation": "Preparing narration…",
                "assembly": "Assembling audiobook…",
                "metadata": "Saving audiobook details…",
            }[event.stage])

    def _busy(self, running: bool, status: str = "") -> None:
        """Toggle UI enabled state and show the progress bar only while running.

        The convert button stays enabled on purpose: while a job runs, clicking
        it queues the next one.
        """
        self.convert_tab.voice_picker.preview_btn.setEnabled(not running)
        self.convert_tab.review_btn.setEnabled(not running)
        self.convert_tab.compare_btn.setEnabled(not running)
        self.pause_btn.setVisible(running and self.queue.current is not None)
        self.cancel_btn.setVisible(running and self.queue.current is not None)
        self.progress.setVisible(running)
        if running:
            self.progress.setRange(0, 0)  # indeterminate until first % arrives
        if status:
            self.status.setText(status)

    def _start(self, worker, start_status: str) -> None:
        """Run a one-off worker (a preview) that isn't part of the queue."""
        self._worker = worker
        worker.message.connect(self._append_log)
        worker.progress.connect(self._on_progress)
        worker.succeeded.connect(lambda _: self.status.setText("Voice sample opened."))
        worker.failed.connect(self._on_failure)
        worker.finished.connect(self._on_worker_finished)
        self.log_view.clear()
        self.status.setText(start_status)
        self._busy(True)
        worker.start()

    def _play_last(self) -> None:
        if self._last_output and Path(self._last_output).exists():
            open_in_default_app(Path(self._last_output))
        else:
            QMessageBox.information(self, "No file", "No generated audio file to play yet.")

    def _show_created(self, path: str) -> None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle("Success")
        box.setText("Audio file created:")
        notes = self._rendered.get(path, "")
        box.setInformativeText(f"{path}\n\n{notes}" if notes else path)
        open_btn = box.addButton("Open file", QMessageBox.AcceptRole)
        box.addButton("Close", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is open_btn:
            open_in_default_app(Path(path))

    def _on_failure(self, message: str) -> None:
        self._busy(False)
        self.status.setText("Failed.")
        QMessageBox.critical(self, "Error", message)

    # -- the queue ----------------------------------------------------------- #
    def _sync_queue_button(self) -> None:
        waiting = len(self.queue)
        self.queue_btn.setText(f"≡ {waiting}" if waiting else "≡")
        noun = f"{waiting} waiting" if waiting else "empty"
        self.queue_btn.setToolTip(f"Conversion queue — {noun}")
        self.start_queue_btn.setVisible(self._queue_paused and waiting > 0)

    def _persist_queue(self) -> None:
        if self._queue_path is not None:
            try:
                self.queue.save(self._queue_path)
            except OSError as exc:
                self._append_log(f"Couldn't save the conversion queue: {exc}")
                self.status.setText("Couldn't save the conversion queue.")

    def _start_waiting(self) -> None:
        self._queue_paused = False
        self._sync_queue_button()
        self._maybe_start_next()

    def _pause_conversion(self) -> None:
        control = self._worker.control
        if control.paused:
            control.resume()
            self.pause_btn.setText("Pause")
            self.status.setText("Resuming…")
        else:
            control.pause()
            self.pause_btn.setText("Resume")
            self.status.setText("Pausing after current work finishes…")

    def _cancel_conversion(self) -> None:
        self._worker.cancel()
        self.pause_btn.setEnabled(False)
        self.cancel_btn.setEnabled(False)
        self.status.setText("Cancelling…")

    def _confirm_warnings(self, warnings: list[str]) -> None:
        worker = self._worker
        if self._closing or worker.control.cancelled:
            worker.answer_warnings(False)
            return
        answer = QMessageBox.warning(
            self, "Review extraction warnings",
            "\n\n".join(warnings) + "\n\nCreate the audiobook with the available text?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        worker.answer_warnings(answer == QMessageBox.StandardButton.Yes)

    def _show_queue(self) -> None:
        QueueDialog(self.queue, self).exec()

    def _maybe_start_next(self) -> None:
        if self._worker is not None or self._queue_paused or self._closing:
            return
        job = self.queue.pop_next()
        if job is not None:
            self._start_conversion(job)

    def _start_conversion(self, job: ConversionJob) -> None:
        worker = ConversionWorker(**job.params)
        self._worker = worker
        worker.message.connect(self._append_log)
        worker.progress.connect(self._on_progress)
        worker.succeeded.connect(self._on_job_success)
        worker.failed.connect(self._on_job_failure)
        worker.cancelled.connect(self._on_job_cancelled)
        worker.warnings.connect(self._confirm_warnings)
        worker.rendered.connect(self._on_job_rendered)
        worker.finished.connect(self._on_worker_finished)
        if self._batch:
            self._append_log(f"— {job.name} —")
        else:
            self.log_view.clear()  # first job of a fresh batch
        self.status.setText(f"Converting {job.name}…")
        self.pause_btn.setText("Pause")
        self.pause_btn.setEnabled(True)
        self.cancel_btn.setEnabled(True)
        self._busy(True)
        worker.start()

    def _on_job_success(self, path: str) -> None:
        self._retry_current = False
        self._batch.append((self.queue.current, True, path))
        self._last_output = path
        self.play_btn.setEnabled(True)
        self.status.setText(f"Done → {path}")

    def _on_job_rendered(self, result) -> None:
        files = [result.text_path, result.speech.transcript]
        lines = [f"Also saved {file.name}" for file in files if file is not None]
        lines.extend(result.warnings)
        self._rendered[str(result.path)] = "\n".join(lines)

    def _on_job_failure(self, message: str) -> None:
        job = self.queue.current
        self._batch.append((job, False, message))
        self.status.setText(f"Failed: {job.name}" if job else "Failed.")

    def _on_job_cancelled(self) -> None:
        kept = self.queue.current and self.queue.current.params.get("resume")
        self.status.setText("Cancelled. Completed chunks were kept." if kept else "Conversion cancelled.")

    def _on_worker_finished(self) -> None:
        """One worker ended (conversion or preview): advance the queue."""
        self._worker = None
        if self.queue.current is not None:
            if self._retry_current:
                self.queue.defer_current()
                self._retry_current = False
            else:
                self.queue.finish_current()
        if self._closing:
            QTimer.singleShot(0, self.close)
            return
        self._maybe_start_next()
        if self._worker is not None:
            return
        self._busy(False)
        if self._batch:
            self._finish_batch()

    def closeEvent(self, event) -> None:
        if self._worker is not None and self._worker.isRunning():
            event.ignore()
            if self._closing:
                return
            if self.queue.current is not None:
                answer = QMessageBox.question(
                    self, "Conversion running",
                    "Stop the current conversion and quit? You can restart it from the saved queue.",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
                self._retry_current = True
                self._cancel_conversion()
            self._closing = True
            return
        self.convert_tab.save_preferences()
        super().closeEvent(event)

    def _finish_batch(self) -> None:
        """Report the drained queue: one dialog for the batch, not one per book."""
        results, self._batch = self._batch, []
        if len(results) == 1:
            job, ok, payload = results[0]
            if ok:
                self._show_created(payload)
            else:
                QMessageBox.critical(self, "Error", payload)
            self._rendered.clear()
            return

        failures = [r for r in results if not r[1]]
        lines = [
            (f"✓ {job.name} → {payload}\n{self._rendered.get(payload, '')}").rstrip()
            if ok else f"✗ {job.name}: {payload}"
            for job, ok, payload in results
        ]
        self.status.setText(f"Queue finished — {len(results) - len(failures)} of {len(results)} succeeded.")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning if failures else QMessageBox.Information)
        box.setWindowTitle("Queue finished")
        box.setText(f"{len(results) - len(failures)} of {len(results)} audiobooks created.")
        box.setInformativeText("\n".join(lines))
        box.exec()
        self._rendered.clear()

    # -- actions ----------------------------------------------------------- #
    def _on_convert(self) -> None:
        try:
            params = self.convert_tab.gather()
        except ValueError as exc:
            QMessageBox.warning(self, "Missing information", str(exc))
            return
        if self.queue.holds_output(params["output_path"]):
            QMessageBox.information(
                self,
                "Already queued",
                f"A queued conversion already writes to:\n{params['output_path']}\n\n"
                "Change the output file to queue this again.",
            )
            return
        if params["prepared"] is None and not self.convert_tab.confirm_reprepare():
            return
        job = ConversionJob(name=self.convert_tab.source_name(), params=params)
        self.convert_tab.save_preferences()
        self.queue.add(job)
        if self._worker is not None:
            self._append_log(f"Queued: {job.name} ({len(self.queue)} waiting)")
        self._maybe_start_next()

    def _review(self) -> None:
        self._with_prepared(self._show_narration_review)

    def _show_narration_review(self, prepared, params: dict) -> None:
        dialog = NarrationReview(prepared, self.convert_tab.speed.value(), self._compare_text, self)
        if dialog.exec() == QDialog.Accepted:
            self.convert_tab.remember_review(dialog.prepared, params)

    def _compare(self) -> None:
        if self.convert_tab._source is not None:
            self._with_prepared(lambda prepared, _: self._compare_text(prepared.chapters[0].text), audition=True)
        else:
            self._compare_text("")

    def _compare_text(self, text: str) -> None:
        tab = self.convert_tab
        dialog = VoiceComparison(
            tab.current_engine(), tab.voice_picker.current_voice(), tab.speed.value(), text, self._state, self
        )
        if dialog.exec() == QDialog.Accepted:
            tab.voice_picker.select_voice(dialog.voice)
            tab.save_preferences()

    def _with_prepared(self, ready, *, audition: bool = False) -> None:
        tab = self.convert_tab
        if self._worker is not None:
            return
        try:
            params = tab.preparation_params()
        except ValueError as exc:
            QMessageBox.warning(self, "Couldn't prepare narration", str(exc))
            return
        if tab.matches_review(params):
            ready(deepcopy(tab._reviewed), params)
            return
        if not audition and not tab.confirm_reprepare():
            return
        if audition:
            # Normalized narration can be reviewed explicitly. Auditioning a
            # first passage should not make a remote request for the whole book.
            params["normalizer"] = "off"
            params["chapters"] = "1"
        self._preparation = ready, params
        worker = self._worker = PreparationWorker(**params)
        worker.finished.connect(self._on_preparation_finished)
        tab.setEnabled(False)
        self.convert_tab.convert_btn.setEnabled(False)
        self.gear.setEnabled(False)
        self._busy(True, "Preparing narration…")
        worker.start()

    def _on_preparation_finished(self) -> None:
        worker, self._worker = self._worker, None
        ready, params = self._preparation
        worker.deleteLater()
        self.convert_tab.setEnabled(True)
        self.convert_tab.convert_btn.setEnabled(True)
        self.gear.setEnabled(True)
        self._busy(False, "Ready")
        if self._closing:
            QTimer.singleShot(0, self.close)
            return
        if worker.result is not None:
            ready(worker.result, params)
        else:
            QMessageBox.warning(self, "Couldn't prepare narration", worker.error)
        self._maybe_start_next()

    def _preview(self, picker: VoicePicker, speed: SpeedControl) -> None:
        voice = picker.current_voice()
        if not voice:
            QMessageBox.warning(self, "No voice", "Please select a voice to preview.")
            return
        engine = self.convert_tab.current_engine()
        rate = speed.value()

        def play(text=None):
            self._start(PreviewWorker(voice, rate, engine=engine, text=text), f"Previewing {voice}…")

        if self.convert_tab._source is not None:
            self._with_prepared(lambda prepared, _: play(excerpt(prepared.chapters[0].text)), audition=True)
        else:
            play()


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("echo")
    apply_theme(app)
    gstyle.watch_system_theme(app)  # follow live OS light/dark flips in system mode

    # Locate ffmpeg up front (bundled with a frozen build, else imageio-ffmpeg's, else
    # PATH) so a missing install is reported before a conversion has run.
    from echo.audio.mp3_utils import configure_ffmpeg

    if configure_ffmpeg() is None:
        logging.getLogger("echo").warning(
            "ffmpeg was not found — audio cannot be assembled. Install it with "
            "`brew install ffmpeg`."
        )

    data = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation))
    window = MainWindow(state=QSettings("echo", "echo"), queue_path=data / "queue.json")
    window.show()
    try:
        return app.exec()
    finally:
        if window._worker is not None and window._worker.isRunning():
            if isinstance(window._worker, ConversionWorker):
                window._worker.cancel()
            window._worker.wait()
        # Destroy the widget tree while QApplication is still alive, not during
        # PySide's interpreter shutdown when shared tool buttons may outlive it.
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


if __name__ == "__main__":
    sys.exit(main())
