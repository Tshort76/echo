"""EPUB extraction.

EPUB is XHTML underneath, so the tag names already tell us the structure —
there is nothing to infer. Reading order follows the spine rather than
``get_items()`` order, which is arbitrary.
"""

import logging
from pathlib import Path

from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from ebooklib import ITEM_DOCUMENT, epub

from echo_app.document import Block, BlockKind, Document
from echo_app.extractors.text import strip_gutenberg_blocks

log = logging.getLogger(__name__)

_TAG_KINDS = {
    "h1": (BlockKind.HEADING, 1),
    "h2": (BlockKind.HEADING, 2),
    "h3": (BlockKind.HEADING, 3),
    "h4": (BlockKind.HEADING, 4),
    "h5": (BlockKind.HEADING, 5),
    "h6": (BlockKind.HEADING, 6),
    "p": (BlockKind.PARAGRAPH, 0),
    "blockquote": (BlockKind.QUOTE, 0),
    "li": (BlockKind.LIST, 0),
    "table": (BlockKind.TABLE, 0),
    "pre": (BlockKind.CODE, 0),
    "figcaption": (BlockKind.FIGURE, 0),
}
_CONTAINERS = {"address", "article", "aside", "dd", "div", "dl", "dt", "footer", "header", "main", "ol", "section", "ul"}
_VERBATIM = {BlockKind.TABLE, BlockKind.CODE, BlockKind.FIGURE, BlockKind.FOOTNOTE}


def _spine_documents(book: epub.EpubBook) -> list:
    """Content documents in spine (reading) order, falling back to file order."""
    ordered = []
    for item_id, _linear in book.spine:
        item = book.get_item_with_id(item_id)
        if item is not None and item.get_type() == ITEM_DOCUMENT:
            ordered.append(item)
    if ordered:
        return ordered
    return [i for i in book.get_items() if i.get_type() == ITEM_DOCUMENT]


def _blocks_from_html(html: bytes) -> list[Block]:
    soup = BeautifulSoup(html, "html.parser")
    for junk in soup(["script", "style", "nav", "head"]):
        junk.decompose()

    blocks: list[Block] = []
    for reference in soup.select('[epub\\:type~="noteref"], [role="doc-noteref"]'):
        reference.decompose()

    def walk(container: Tag, kind: BlockKind = BlockKind.PARAGRAPH, level: int = 0) -> None:
        pending: list[str] = []

        def flush() -> None:
            value = " ".join("".join(pending).split())
            if value:
                blocks.append(Block(kind, value, level=level))
            pending.clear()

        def visit(node) -> None:
            if isinstance(node, Comment):
                return
            if isinstance(node, NavigableString):
                pending.append(str(node))
                return
            if not isinstance(node, Tag):
                return
            if node.name == "br":
                pending.append(" ")
                return

            types = (node.get("epub:type") or "").split()
            role = node.get("role")
            if {"footnote", "endnote"} & set(types) or role in {"doc-footnote", "doc-endnote"}:
                child_kind, child_level = BlockKind.FOOTNOTE, 0
            elif "pagebreak" in types or role == "doc-pagebreak":
                child_kind, child_level = BlockKind.PAGE_ARTIFACT, 0
            else:
                child_kind, child_level = _TAG_KINDS.get(node.name, (kind, level))
                if node.name == "p" and kind in (BlockKind.QUOTE, BlockKind.LIST):
                    child_kind = kind

            if child_kind == BlockKind.PAGE_ARTIFACT:
                # A page marker can occur inside a sentence.
                return
            if child_kind in _VERBATIM:
                flush()
                value = " ".join(node.get_text(" ", strip=True).split())
                if value:
                    blocks.append(Block(child_kind, value))
            elif node.name in _TAG_KINDS or node.name in _CONTAINERS:
                flush()
                walk(node, child_kind, child_level)
            else:
                # Inline elements share the parent buffer, including punctuation
                # immediately outside an emphasized span.
                for child in node.children:
                    visit(child)

        for child in container.children:
            visit(child)
        flush()

    walk(soup.body or soup)
    return blocks


def extract_epub(epub_path: str | Path) -> Document:
    """Extract an EPUB into a structured :class:`Document`."""
    epub_path = Path(epub_path)
    book = epub.read_epub(str(epub_path))

    items = _spine_documents(book)
    blocks: list[Block] = []
    for item in items:
        blocks.extend(_blocks_from_html(item.content))

    def _meta(name: str) -> str | None:
        values = book.get_metadata("DC", name)
        return values[0][0] if values else None

    # Project Gutenberg EPUBs carry the same licence boilerplate as their .txt
    # editions, as their own paragraphs.
    blocks, stripped = strip_gutenberg_blocks(blocks)

    return Document(
        blocks=blocks,
        title=_meta("title"),
        author=_meta("creator"),
        source_path=epub_path,
        provenance={
            "backend": "ebooklib",
            "documents": len(items),
            "gutenberg_stripped": stripped,
        },
    )


def extract_epub_text(epub_path: str | Path) -> str:
    """Backwards-compatible helper returning the EPUB's text as one string."""
    return extract_epub(epub_path).as_text()
