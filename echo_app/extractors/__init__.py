"""Extractors: file on disk -> :class:`~echo_app.document.Document`.

One dispatch point, one protocol. Adding a format means adding a function and a
suffix to :data:`_BY_SUFFIX`, not touching the pipeline.

A Docling escalation is available for PDFs whose text layer comes back sparse or
badly ordered; it is optional and lazily imported, so the CLI stays light for the
common case.
"""

from __future__ import annotations

import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable, Protocol

from echo_app.document import Document

log = logging.getLogger(__name__)


class Extractor(Protocol):
    """Anything that turns a path into a Document."""

    def __call__(self, path: Path, **configs) -> Document: ...


def _extract_pdf(path: Path, **configs) -> Document:
    from echo_app.extractors.pdfs import extract_pdf

    doc = extract_pdf(
        path,
        first_page=configs.get("first_page"),
        last_page=configs.get("last_page"),
        force_ocr=configs.get("force_ocr", False),
    )

    explicit = configs.get("use_docling")
    if not configs.get("force_ocr") and (explicit or _looks_sparse(doc) or doc.provenance.get("unreadable_pages")):
        better = _try_docling(doc, configs)
        if better is not None and better.char_count and (explicit or better.char_count > doc.char_count):
            # The Markdown export does not preserve page attribution. Keep
            # first-pass warnings and mark their source so the user can check.
            warnings = [f"PDF first pass: {warning}" for warning in doc.provenance.get("warnings", [])]
            warnings.extend(better.provenance.get("warnings", []))
            better.provenance = {**doc.provenance, **better.provenance, "warnings": warnings}
            better.title = better.title or doc.title
            better.author = better.author or doc.author
            return better
        if explicit and better is not None and not better.char_count:
            doc.provenance.setdefault("warnings", []).append(
                "Docling found no readable text. Kept the first extraction."
            )
    elif explicit and configs.get("force_ocr"):
        doc.provenance.setdefault("warnings", []).append(
            "Skipped Docling because forced OCR was selected."
        )
    return doc


def _looks_sparse(doc: Document) -> bool:
    """Heuristic escalation trigger: very little text per page suggests the fast
    path mis-read the layout."""
    pages = doc.provenance.get("pages") or 0
    if not pages:
        return False
    per_page = doc.char_count / pages
    if per_page < 200:
        log.info(f"Only {per_page:.0f} characters per page extracted; trying Docling if available")
        return True
    return False


def _try_docling(doc: Document, configs: dict) -> Document | None:
    try:
        from echo_app.extractors.docling_ext import extract_with_docling
    except ImportError:
        extract_with_docling = None
    reason = "Docling is not installed. Install it with `pip install docling`."
    try:
        if extract_with_docling:
            path = doc.source_path
            first, last = configs.get("first_page"), configs.get("last_page")
            if first is None and last is None:
                return extract_with_docling(path)
            # Pass Docling a temporary PDF containing only the selected pages.
            # This keeps the same page range regardless of Docling's version.
            import pymupdf

            with TemporaryDirectory(prefix="echo-docling-") as directory:
                selection = Path(directory) / path.name
                with pymupdf.open(path) as source, pymupdf.open() as subset:
                    subset.insert_pdf(
                        source, from_page=max(1, first or 1) - 1, to_page=min(len(source), last or len(source)) - 1,
                    )
                    subset.save(selection)
                converted = extract_with_docling(selection)
                converted.source_path = path
                return converted
    except Exception as ex:
        reason = f"Docling extraction failed. {ex}"
    if configs.get("use_docling"):
        doc.provenance.setdefault("warnings", []).append(reason)
    else:
        log.info(reason)
    return None


def _extract_txt(path: Path, **_configs) -> Document:
    from echo_app.extractors.text import extract_txt

    return extract_txt(path)


def _extract_md(path: Path, **_configs) -> Document:
    from echo_app.extractors.text import extract_markdown

    return extract_markdown(path)


def _extract_epub(path: Path, **_configs) -> Document:
    from echo_app.extractors.misc import extract_epub

    return extract_epub(path)


_BY_SUFFIX: dict[str, Callable[..., Document]] = {
    ".pdf": _extract_pdf,
    ".txt": _extract_txt,
    ".text": _extract_txt,
    ".md": _extract_md,
    ".markdown": _extract_md,
    ".epub": _extract_epub,
}

SUPPORTED_SUFFIXES = tuple(sorted(_BY_SUFFIX))


def extract(path: str | Path, **configs) -> Document:
    """Parse ``path`` into a structured Document, dispatching on its suffix."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"No such file: {path}")

    extractor = _BY_SUFFIX.get(path.suffix.lower())
    if extractor is None:
        raise NotImplementedError(
            f"echo does not support {path.suffix or 'extension-less'} files. "
            f"Supported: {', '.join(SUPPORTED_SUFFIXES)}"
        )

    doc = extractor(path, **configs)
    warnings = doc.provenance.get("warnings", [])
    for warning in warnings:
        log.warning(warning)
    if not doc.spoken():
        reason = "\n".join(warnings) or doc.provenance.get("ocr_error")
        raise ValueError(
            f"No readable text was extracted from {path}." + (f"\n{reason}" if reason else "")
        )

    doc.title = doc.title or path.stem
    log.info(
        f"Extracted {len(doc.blocks)} block(s), {doc.char_count:,} spoken characters "
        f"from {path.name} via {doc.provenance.get('backend', '?')}"
    )
    return doc
