"""PDF extraction.

Two changes from the original: structure comes from ``pymupdf4llm`` (which emits
markdown with real headings and tables) instead of being inferred from line
lengths, and OCR runs through PyMuPDF's own Tesseract integration instead of
``pdf2image`` + Poppler + OpenCV. That removes three dependencies and a
``POPPLER_PATH`` environment variable from the install story.
"""

import logging
import re
from collections import defaultdict
from pathlib import Path
from typing import Optional

import pymupdf as pp

from echo_app.document import Block, BlockKind, Document
from echo_app.extractors.markdown import blocks_from_markdown
from echo_app.extractors.text import blocks_from_plain_text

log = logging.getLogger(__name__)

_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PICTURE_TEXT = re.compile(r"<!\s*(?:--|,)?\s*(?:start|end) of picture text\s*(?:--|,)?\s*>", re.IGNORECASE)
_WRAPPED_HYPHEN = re.compile(r"(?<=\w)-[ \t]*\n[ \t]*(?=\w)")
_SOFT_HYPHEN = re.compile(r"\xad(?:[ \t]*\n[ \t]*)?")
MAX_PAGE = 999999

_OCR_HELP = (
    "This PDF has pages with no extractable text, so OCR is required — but "
    "Tesseract is not available to PyMuPDF. Install Tesseract (on macOS: "
    "`brew install tesseract`) and make sure TESSDATA_PREFIX points at its "
    "tessdata directory, or use a text-based PDF."
)


def name_for_file(pdf_path: str, ext: str = "mp3") -> str:
    p = Path(pdf_path)
    return p.name.replace(p.suffix, "." + ext)


def _clean_up_text(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    text = _SOFT_HYPHEN.sub("", text)
    # A hard hyphen can be part of a compound. Keep it when joining the line.
    text = _WRAPPED_HYPHEN.sub("-", text)
    text = text.replace("\xa0", " ")
    text = _CONTROL_CHARACTERS.sub("", text)
    return text


class OCRUnavailable(RuntimeError):
    """OCR cannot be started on this system."""


def ocr_page(page: pp.Page, dpi: int = 200) -> str:
    """OCR a single page using PyMuPDF's built-in Tesseract bridge."""
    try:
        textpage = page.get_textpage_ocr(dpi=dpi, full=True)
    except (RuntimeError, ValueError) as ex:
        reason = str(ex).casefold()
        if "tessdata" in reason or "tesseract" in reason:
            raise OCRUnavailable(_OCR_HELP) from ex
        raise RuntimeError(f"OCR failed: {ex}") from ex
    return _ordered_page_text(page, textpage=textpage)


def layout_markdown(document: pp.Document, pages: list[int]) -> list[dict] | None:
    """Per-page markdown from ``pymupdf4llm``, or ``None`` if it isn't installed.

    Kept optional because pymupdf4llm pulls ``pymupdf-layout`` → ``onnxruntime``,
    roughly 180 MB of ONNX inference machinery. That is a poor deal for someone who
    only wants cloud voices, so the lite install leaves it out and PDFs fall back to
    PyMuPDF's own text extraction — see :func:`extract_pdf`.
    """
    try:
        import pymupdf4llm  # noqa: PLC0415
    except ImportError:
        log.info(
            "pymupdf4llm is not installed, so PDF headings won't be detected and "
            "chapters will be coarser. Install it with "
            "`pip install -r requirements-pdf-layout.txt` for structured extraction."
        )
        return None

    return pymupdf4llm.to_markdown(
        document,
        pages=pages,
        page_chunks=True,
        ignore_images=True,
        ignore_graphics=True,
        show_progress=False,
    )


def _page_range(document: pp.Document, first_page: int | None, last_page: int | None) -> list[int]:
    """Resolve a 1-indexed inclusive page range to 0-indexed page numbers."""
    first = max(1, first_page or 1)
    last = min(len(document), last_page or MAX_PAGE)
    return list(range(first - 1, last))


def _ordered_page_text(page: pp.Page, *, textpage=None) -> str:
    """Read clearly separated columns down the left, then down the right."""
    midpoint = page.rect.x0 + page.rect.width / 2
    raw = page.get_text("dict", textpage=textpage, flags=pp.TEXTFLAGS_DICT & ~pp.TEXT_PRESERVE_IMAGES)
    blocks = []
    for block in raw.get("blocks", []):
        # PyMuPDF sometimes merges two same-height lines on opposite sides of
        # the gutter into a block. Separate the lines before sorting.
        lines_by_column = defaultdict(list)
        for line in block.get("lines", []):
            x0, _, x1, _ = line["bbox"]
            column = "left" if x1 <= midpoint else "right" if x0 >= midpoint else "spanning"
            lines_by_column[column].append(line)
        for lines in lines_by_column.values():
            value = "\n".join("".join(span["text"] for span in line["spans"]) for line in lines)
            rect = pp.Rect(lines[0]["bbox"])
            for line in lines[1:]:
                rect |= pp.Rect(line["bbox"])
            if value.strip():
                blocks.append((*rect, value))
    left = [b for b in blocks if b[2] <= midpoint]
    right = [b for b in blocks if b[0] >= midpoint]

    def above(block):
        return block[1], block[0]

    # Require overlapping vertical spans and multiple substantial blocks on
    # each side. Sparse sidebars or isolated labels keep the parser's order.
    l_body = [b for b in left if len(b[4].strip()) >= 40]
    r_body = [b for b in right if len(b[4].strip()) >= 40]
    if len(l_body) < 2 or len(r_body) < 2:
        return page.get_text("text", textpage=textpage)
    top = max(min(b[1] for b in l_body), min(b[1] for b in r_body))
    bottom = min(max(b[3] for b in l_body), max(b[3] for b in r_body))
    if top >= bottom:
        return page.get_text("text", textpage=textpage)
    spanning = sorted((b for b in blocks if b[0] < midpoint < b[2]), key=above)
    if any(b[1] < bottom and b[3] > top for b in spanning):
        return page.get_text("text", textpage=textpage)
    ordered = [b for b in spanning if b[3] <= top]
    ordered += sorted(left, key=above) + sorted(right, key=above)
    ordered += [b for b in spanning if b[1] >= bottom]
    return "\n\n".join(b[4].strip() for b in ordered)


def _layout_pages(chunks: list[dict], pages: list[int]) -> dict[int, str]:
    # Both layout backends are expected to label their Markdown pages with a
    # 1-indexed page number. Only use position when no chunks are missing.
    indexed = {}
    selected = set(pages)
    for chunk in chunks:
        meta = chunk.get("metadata") or {}
        number = meta.get("page_number", meta.get("page"))
        if isinstance(number, int) and number - 1 in selected:
            indexed[number - 1] = chunk.get("text") or ""
    return indexed or (
        {page: chunk.get("text") or "" for page, chunk in zip(pages, chunks)} if len(chunks) == len(pages) else {}
    )


def _plain_blocks(text: str, page: int) -> list[Block]:
    blocks = blocks_from_plain_text(_clean_up_text(text) or "")
    for block in blocks:
        block.page = page
    return blocks


def _use_outline_title(blocks: list[Block], title: str) -> None:
    # Avoid repeating an existing title. Promote the matching text, or use a
    # bookmark as the page's chapter title only when no heading was extracted.
    if not blocks or not title:
        return
    key = title.casefold().strip(" .")
    for block in blocks[:3]:
        if block.is_spoken and block.text.casefold().strip(" .") == key:
            block.kind = BlockKind.HEADING
            block.level = 1
            return
    if any(b.kind == BlockKind.HEADING for b in blocks[:3]):
        return
    if any(b.is_spoken and b.text.casefold().startswith(key) for b in blocks[:3]):
        return
    blocks.insert(0, Block(BlockKind.HEADING, title, level=1, page=blocks[0].page))


def extract_pdf(
    pdf_path: str | Path,
    first_page: int | None = None,
    last_page: int | None = None,
    force_ocr: bool = False,
) -> Document:
    """Extract a PDF into a structured :class:`Document`."""
    pdf_path = Path(pdf_path)
    ocr_pages: list[int] = []
    unreadable_pages: list[int] = []
    ocr_failed_pages: list[int] = []
    warnings: list[str] = []
    ocr_layout_pages: list[int] = []

    with pp.open(pdf_path) as document:
        pages = _page_range(document, first_page, last_page)
        if not pages:
            raise ValueError(f"{pdf_path} has no pages in the requested range")
        log.info(f"Extracting {len(pages)} page(s) of content from {pdf_path}")

        blocks: list[Block] = []
        chunks: list[dict] | None = None
        if not force_ocr:
            try:
                chunks = layout_markdown(document, pages)
            except (RuntimeError, ValueError) as ex:
                warnings.append(f"PDF layout extraction failed. Used the PDF text layer or OCR instead. {ex}")
        layout = _layout_pages(chunks or [], pages)
        if chunks is not None and len(layout) != len(pages):
            warnings.append("PDF layout extraction omitted pages. Used the PDF text layer or OCR for those pages.")
        # A table of contents can supply chapter titles to the lite extractor.
        outline = {}
        for level, title, number in document.get_toc():
            if level == 1 and number > 0 and title.strip():
                outline.setdefault(number, title.strip())

        ocr_error: str | None = None
        unavailable = False
        for page_no in pages:
            page = document[page_no]
            number = page_no + 1
            md = layout.get(page_no, "")
            clean_md = re.sub(r"<br\s*/?>", "\n", _PICTURE_TEXT.sub(" ", md), flags=re.IGNORECASE)
            layout_blocks = blocks_from_markdown(clean_md, page=number)
            picture_text = bool(_PICTURE_TEXT.search(md))
            plain = ""
            if not force_ocr and (not layout_blocks or picture_text):
                plain = _ordered_page_text(page)
            scanned = picture_text and len(plain.strip()) < 40

            if layout_blocks and not scanned:
                page_blocks = layout_blocks
            elif plain.strip() and not scanned:
                page_blocks = _plain_blocks(plain, number)
            else:
                page_blocks = []
                if not unavailable:
                    try:
                        page_blocks = _plain_blocks(ocr_page(page), number)
                    except RuntimeError as ex:
                        unavailable = isinstance(ex, OCRUnavailable)
                        ocr_error = str(ex)
                        ocr_failed_pages.append(number)
                    if page_blocks:
                        ocr_pages.append(number)
                else:
                    ocr_failed_pages.append(number)
                if not page_blocks and scanned and layout_blocks:
                    page_blocks = layout_blocks
                    ocr_layout_pages.append(number)

            if page_blocks and any(b.is_spoken for b in page_blocks):
                _use_outline_title(page_blocks, outline.get(number, ""))
            elif not page_blocks:
                unreadable_pages.append(number)
            blocks.extend(page_blocks)

        meta = document.metadata or {}

    if ocr_pages:
        log.info(f"Used OCR for {len(ocr_pages)} page(s): {ocr_pages[:20]}")
    if unreadable_pages:
        warnings.append("No text was extracted from PDF pages " + ", ".join(map(str, unreadable_pages)) + ".")
    if ocr_failed_pages:
        warnings.append("OCR failed on PDF pages " + ", ".join(map(str, ocr_failed_pages)) + f". {ocr_error}")
    if ocr_layout_pages:
        warnings.append("Used layout-recovered picture text on PDF pages "
                        + ", ".join(map(str, ocr_layout_pages)) + ". Review these pages for OCR artifacts.")

    return Document(
        blocks=blocks,
        title=(meta.get("title") or "").strip() or None,
        author=(meta.get("author") or "").strip() or None,
        source_path=pdf_path,
        provenance={
            "backend": "ocr" if force_ocr else ("pymupdf4llm" if layout else "pymupdf"),
            "pages": len(pages),
            "ocr_pages": ocr_pages,
            "ocr_error": ocr_error,
            "ocr_failed_pages": ocr_failed_pages,
            "unreadable_pages": unreadable_pages,
            "warnings": warnings,
        },
    )


# ─────────────────────────────────────────────────────────────────────────────
# Annotation extraction — unrelated to the audio pipeline, but a useful feature
# of this module for pulling highlights out of a marked-up PDF.
# ─────────────────────────────────────────────────────────────────────────────


def _get_highlighted_content(page: pp.Page, ann: pp.Annot) -> dict:
    _text = []
    # annotation.vertices contains vertices of a polygon.  For highlights, the shapes are
    # rectangular, with one rectangle corresponding to one line of highlights.  Vertices
    # does not assume a rectangle, so we are given 4 vertices per rectangle but only need
    # 2 (adjacent corners).
    for i in range(0, len(ann.vertices), 4):
        rect = pp.Rect(ann.vertices[i], ann.vertices[i + 3])
        _text.append(page.get_text("text", clip=rect).strip())
    return {"text": " ".join(_text), "color": ann.colors, "note": ann.info.get("content")}


def _contents_by_type(page: pp.Page, ann: pp.Annot) -> dict:
    # https://pymupdf.readthedocs.io/en/latest/vars.html#annotationtypes
    _type = ann.type  # tuple of form (id, desc1, desc2)
    match _type[0]:
        case 8 | 9:  # HIGHLIGHT or UNDERLINE
            content = _get_highlighted_content(page, ann)
        case _:
            content = {"note": ann.info.get("content")}
    return {"type": _type[-1], **content}


def extract_annotations(
    pdf_path: str | Path,
    first_page: int | None = None,
    last_page: int | None = None,
) -> list[dict]:
    """Collect highlights, underlines and notes from a PDF."""
    with pp.open(pdf_path) as document:
        out = []
        for page_no in _page_range(document, first_page, last_page):
            page = document[page_no]
            out.extend({**_contents_by_type(page, a), "page": page_no + 1} for a in page.annots())
    return out
