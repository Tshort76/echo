"""Source controls for the conversion window."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QButtonGroup, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QSizePolicy, QStyle, QVBoxLayout, QWidget,
)

from echo_app import constants as ec
from gui import sources as gs


def section(title: str) -> QFrame:
    card = QFrame()
    card.setObjectName("card")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(14, 12, 14, 12)
    layout.setSpacing(8)
    heading = QLabel(title)
    heading.setObjectName("sectionHeading")
    layout.addWidget(heading)
    return card


def research_depth() -> QComboBox:
    depth = QComboBox()
    depth.setAccessibleName("Research depth")
    depth.addItem("Standard — a few minutes", "standard")
    depth.addItem("Max — many more searches, slower", "max")
    depth.addItem("Pro", "pro")
    depth.setCurrentIndex(max(0, depth.findData(ec.RESEARCH_AGENT)))
    return depth


class SourcePicker(QFrame):
    """Show just the active input or the selected document's details."""

    change_requested = Signal(str)

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        tabs = QHBoxLayout()
        tabs.setSpacing(5)
        self.group = QButtonGroup(self)
        self.tabs = {}
        for kind, title in ((gs.FILE, "File"), (gs.GUTENBERG, "Project Gutenberg"), (gs.RESEARCH, "Deep Research")):
            button = QPushButton(title)
            button.setObjectName("sourceTab")
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda checked, key=kind: self.change_requested.emit(key))
            self.group.addButton(button)
            self.tabs[kind] = button
            tabs.addWidget(button, 1)
        layout.addLayout(tabs)

        self.drop = QPushButton()
        self.drop.setAccessibleName("Browse for a document")
        drop_layout = QVBoxLayout(self.drop)
        drop_layout.setSpacing(4)
        prompt = QLabel("⇧ &nbsp; Drop a document here or <u>Browse…</u>")
        prompt.setObjectName("dropPrompt")
        formats = QLabel("PDF, EPUB, Markdown or text")
        formats.setObjectName("dropFormats")
        for label in (prompt, formats):
            label.setAttribute(Qt.WA_TransparentForMouseEvents)
            label.setAlignment(Qt.AlignCenter)
            drop_layout.addWidget(label)
        drop_layout.setAlignment(Qt.AlignCenter)
        self.drop.setObjectName("dropZone")
        self.drop.setMinimumHeight(82)
        self.drop.setCursor(Qt.PointingHandCursor)
        layout.addWidget(self.drop)

        self.catalogue = QWidget()
        search_row = QHBoxLayout(self.catalogue)
        search_row.setContentsMargins(0, 0, 0, 0)
        self.query = QLineEdit()
        self.query.setPlaceholderText("Title or author")
        self.query.setAccessibleName("Gutenberg title or author")
        self.search = QPushButton("Search")
        self.query.returnPressed.connect(self.search.click)
        search_row.addWidget(self.query, 1)
        search_row.addWidget(self.search)
        layout.addWidget(self.catalogue)

        self.research = QWidget()
        research_layout = QVBoxLayout(self.research)
        research_layout.setContentsMargins(0, 0, 0, 0)
        self.topic = QPlainTextEdit()
        self.topic.setPlaceholderText("What should Gemini research?")
        self.topic.setAccessibleName("Research topic")
        self.topic.setTabChangesFocus(True)
        self.topic.setFixedHeight(65)
        self.depth = research_depth()
        self.start = QPushButton("Research…")
        actions = QHBoxLayout()
        actions.addWidget(self.depth)
        actions.addStretch()
        actions.addWidget(self.start)
        research_layout.addWidget(self.topic)
        research_layout.addLayout(actions)
        layout.addWidget(self.research)

        self.book = QWidget()
        row = QHBoxLayout(self.book)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        self.cover = QLabel()
        self.cover.setObjectName("bookCover")
        self.cover.setFixedSize(60, 80)
        self.cover.setAlignment(Qt.AlignCenter)
        row.addWidget(self.cover)
        details = QVBoxLayout()
        details.setSpacing(3)
        self.title = QLineEdit()
        self.title.setObjectName("bookTitle")
        self.title.setReadOnly(True)
        self.title.setAccessibleName("Selected source")
        self.info = QLabel()
        self.info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.info.setTextFormat(Qt.PlainText)
        self.review = QPushButton("Review text…")
        self.review.setObjectName("reviewLink")
        self.review.setCursor(Qt.PointingHandCursor)
        self.review.setToolTip("Edit the text Echo will read and choose chapters. The source stays unchanged.")
        details.addWidget(self.title)
        details.addWidget(self.info)
        details.addWidget(self.review, 0, Qt.AlignLeft)
        row.addLayout(details, 1)
        self.change = QPushButton("Change…")
        row.addWidget(self.change)
        layout.addWidget(self.book)
        self.inputs = {gs.FILE: self.drop, gs.GUTENBERG: self.catalogue, gs.RESEARCH: self.research}
        self.show_input(gs.FILE)

    def show_input(self, kind: str) -> None:
        self.tabs[kind].setChecked(True)
        self.book.hide()
        self.title.clear()
        for key, widget in self.inputs.items():
            widget.setVisible(key == kind)

    def show_book(self, source: gs.SourceSelection) -> None:
        self.tabs[source.kind].setChecked(True)
        for widget in self.inputs.values():
            widget.hide()
        self.book.show()
        self.title.setToolTip(f"{source.display}\n\nReads: {source.path}")
        path = source.meta.get("image_path")
        cover = QPixmap(str(path)) if path else QPixmap()
        if cover.isNull():
            self.cover.setPixmap(self.style().standardIcon(QStyle.SP_FileIcon).pixmap(42, 42))
        else:
            self.cover.setPixmap(cover.scaled(self.cover.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def describe(self, source: gs.SourceSelection, prepared=None) -> None:
        title = (prepared and prepared.title) or source.meta.get("title") or source.path.stem
        author = (prepared and prepared.author) or source.meta.get("author")
        if self.title.text() != title:
            self.title.setText(title)
            self.title.setCursorPosition(0)
        parts = [author, source.path.suffix[1:].upper()]
        self._duration = None
        if prepared:
            count = len(prepared.chapters)
            self._duration = prepared.duration_seconds()
            parts.extend([f"{count} chapter{'s' if count != 1 else ''}", f"{prepared.word_count:,} words"])
        self._details = " · ".join(filter(None, parts))

    def update_duration(self, speed: float) -> None:
        text = self._details
        if self._duration is not None:
            minutes = max(1, round(self._duration / (60 * speed)))
            duration = f"{minutes // 60} hr {minutes % 60} min" if minutes >= 60 else f"{minutes} min"
            text += f" · ~{duration}"
        self.info.setText(text)
        self.info.setToolTip(text)
