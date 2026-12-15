"""Extraction against the real sample documents, plus dispatch and constants."""

import pytest

import echo_app.constants as ec
import echo_app.core as core
from echo_app.document import BlockKind
from echo_app.extractors import SUPPORTED_SUFFIXES, extract


class TestDispatch:
    def test_supported_suffixes_cover_the_documented_formats(self):
        assert {".pdf", ".txt", ".md", ".epub"} <= set(SUPPORTED_SUFFIXES)

    def test_a_missing_file_raises_file_not_found(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            extract(tmp_path / "absent.txt")

    def test_an_unsupported_suffix_lists_what_is_supported(self, tmp_path):
        path = tmp_path / "book.docx"
        path.write_text("x")
        with pytest.raises(NotImplementedError, match="Supported:"):
            extract(path)

    def test_an_empty_file_is_refused(self, tmp_path):
        path = tmp_path / "empty.txt"
        path.write_text("   \n\n  ")
        with pytest.raises(ValueError, match="No readable text"):
            extract(path)

    def test_the_title_falls_back_to_the_filename(self, tmp_path):
        path = tmp_path / "my_book.txt"
        path.write_text("Some prose to read aloud.")
        assert extract(path).title == "my_book"


class TestMarkdownFile:
    def test_headings_become_chapters_and_tables_are_skipped(self, tmp_path):
        path = tmp_path / "b.md"
        path.write_text(
            "# A Book\n\n## One\n\nProse one.\n\n| a | b |\n| - | - |\n\n## Two\n\nProse two.\n",
            encoding="utf-8",
        )
        doc = core.extract_document(path)
        assert doc.title == "A Book"
        script = core.build_script(doc)
        # The bare "# A Book" title carries no prose of its own, so it is spoken at
        # the head of the first real chapter rather than becoming a chapter that
        # says only its own name.
        assert [c.title for c in script.chapters] == ["One", "Two"]
        assert script.utterances()[0].text.startswith("A Book.")
        assert "| a | b |" not in script.as_text()

    def test_footnote_markers_are_removed_from_prose(self, tmp_path):
        path = tmp_path / "f.md"
        path.write_text("She declined to elaborate.1 She had other plans.\n", encoding="utf-8")
        text = core.extract_document(path).as_text()
        assert "elaborate.1" not in text
        assert "elaborate." in text


class TestPlainText:
    def test_gutenberg_boilerplate_is_stripped(self, demo_data):
        doc = core.extract_document(demo_data / "abridged_virgil_from_gutenberg.txt")
        assert doc.provenance.get("gutenberg_stripped") is True
        assert "Project Gutenberg" not in doc.as_text()

    def test_divisions_become_chapters(self, demo_data):
        doc = core.extract_document(demo_data / "abridged_virgil_from_gutenberg.txt")
        script = core.build_script(doc)
        assert len(script.chapters) > 1
        assert any("ECLOGUE" in c.title for c in script.chapters)


class TestEpub:
    def test_mixed_html_preserves_reading_order_and_omits_footnotes(self, tmp_path):
        from ebooklib import epub

        book = epub.EpubBook()
        book.set_identifier("mixed-layout-regression")
        book.set_title("Mixed layout")
        chapter = epub.EpubHtml(title="One", file_name="one.xhtml")
        chapter.content = '''<h1>Chapter One</h1><div>First sentence.</div>
            <p>Second <em>sentence</em>.<a epub:type="noteref" href="#note">1</a></p>
            <blockquote><p>A quotation.</p><table><tr><td>Ignored table.</td></tr></table></blockquote>
            <aside id="note" epub:type="footnote">Ignored note.</aside><div>Last sentence.</div>'''
        book.add_item(chapter)
        book.add_item(epub.EpubNcx())
        book.spine = [chapter]
        path = tmp_path / "mixed.epub"
        epub.write_epub(str(path), book, {"epub3_pages": False})

        assert extract(path).as_text().split("\n\n") == [
            "Chapter One", "First sentence.", "Second sentence.", "A quotation.", "Last sentence.",
        ]

    def test_metadata_and_reading_order(self, demo_data):
        doc = core.extract_document(demo_data / "critique_pure_reason-kant.epub")
        assert doc.title == "The Critique of Pure Reason"
        assert doc.author == "Immanuel Kant"
        assert doc.char_count > 100_000
        assert any(b.kind == BlockKind.HEADING for b in doc.blocks)

    def test_gutenberg_front_and_back_matter_are_stripped(self, demo_data):
        doc = core.extract_document(demo_data / "critique_pure_reason-kant.epub")
        assert doc.provenance.get("gutenberg_stripped") is True
        text = doc.as_text()
        assert "Release date" not in text[:2000]
        assert "PROJECT GUTENBERG LICENSE" not in text

    def test_navigation_sections_are_not_narrated(self, demo_data):
        doc = core.extract_document(demo_data / "critique_pure_reason-kant.epub")
        script = core.build_script(doc)
        assert "Contents" not in [c.title for c in script.chapters]


class TestPdf:
    def test_plain_pdf_cleanup_keeps_unicode_and_explicit_compounds(self):
        from echo_app.extractors.pdfs import _clean_up_text

        assert _clean_up_text("Décembre — 12–15. A three-\nyear old café co\xad\noperated.") == (
            "Décembre — 12–15. A three-year old café cooperated."
        )

    @staticmethod
    def _create_mixed_pdf(path):
        import pymupdf

        with pymupdf.open() as doc:
            doc.new_page().insert_text((50, 75), "First digital page.")
            doc.new_page()
            doc.new_page()
            doc.new_page().insert_text((50, 75), "Last digital page.")
            doc.save(path)

    def test_missing_ocr_reports_all_affected_pages(self, tmp_path, monkeypatch, caplog):
        from echo_app.extractors import pdfs

        path = tmp_path / "mixed.pdf"
        self._create_mixed_pdf(path)
        calls = []

        def no_tesseract(page):
            calls.append(page.number)
            raise pdfs.OCRUnavailable("OCR is unavailable in this test")

        monkeypatch.setattr(pdfs, "layout_markdown", lambda *_: None)
        monkeypatch.setattr(pdfs, "ocr_page", no_tesseract)
        doc = extract(path)
        assert calls == [1]
        assert doc.provenance["ocr_failed_pages"] == [2, 3]
        assert doc.provenance["unreadable_pages"] == [2, 3]
        assert "No text was extracted from PDF pages 2, 3." in caplog.text
        assert doc.as_text() == "First digital page.\n\nLast digital page."

    def test_one_page_ocr_error_does_not_disable_ocr_for_later_pages(self, tmp_path, monkeypatch):
        from echo_app.extractors import pdfs

        path = tmp_path / "mixed.pdf"
        self._create_mixed_pdf(path)

        def ocr(page):
            if page.number == 1:
                raise RuntimeError("Bad page image")
            return "Later scanned text."

        monkeypatch.setattr(pdfs, "layout_markdown", lambda *_: None)
        monkeypatch.setattr(pdfs, "ocr_page", ocr)
        doc = pdfs.extract_pdf(path)
        assert doc.provenance["unreadable_pages"] == [2]
        assert doc.provenance["ocr_pages"] == [3]
        assert "Later scanned text." in doc.as_text()

    def test_layout_page_metadata_keeps_missing_chunks_in_order(self, tmp_path, monkeypatch):
        from echo_app.extractors import pdfs

        path = tmp_path / "mixed.pdf"
        self._create_mixed_pdf(path)
        monkeypatch.setattr(pdfs, "layout_markdown", lambda *_: [
            {"metadata": {"page_number": 2}, "text": "<!, Start of picture text, > Scanned <!, End of picture text, >"},
            {"metadata": {"page_number": 4}, "text": "Last layout page."},
        ])
        monkeypatch.setattr(pdfs, "ocr_page", lambda page: f"OCR page {page.number + 1}.")
        doc = pdfs.extract_pdf(path)
        assert [(block.page, block.text) for block in doc.spoken()] == [
            (1, "First digital page."), (2, "OCR page 2."), (3, "OCR page 3."), (4, "Last layout page."),
        ]

    @pytest.mark.parametrize("layout_text", [
        "<!, Start of picture text, > Scanned text. <!, End of picture text, >",
        "<!-- Start of picture text -->\nScanned text.<br><!-- End of picture text -->",
    ])
    def test_scan_layout_fallback_strips_ocr_sentinels(self, tmp_path, monkeypatch, layout_text):
        from echo_app.extractors import pdfs

        path = tmp_path / "mixed.pdf"
        self._create_mixed_pdf(path)
        monkeypatch.setattr(pdfs, "layout_markdown", lambda *_: [
            {"metadata": {"page_number": 2}, "text": layout_text},
        ])

        def no_ocr(_):
            raise pdfs.OCRUnavailable("Tesseract missing")

        monkeypatch.setattr(pdfs, "ocr_page", no_ocr)
        doc = pdfs.extract_pdf(path, first_page=2, last_page=2)
        assert doc.as_text() == "Scanned text."
        assert any("layout-recovered picture text" in warning for warning in doc.provenance["warnings"])

    def test_lite_path_keeps_clear_two_column_reading_order_and_outline(self, tmp_path, monkeypatch):
        import pymupdf

        from echo_app.extractors import pdfs

        path = tmp_path / "columns.pdf"
        sections = [
            "Left first paragraph, read this at the beginning.",
            "Right first paragraph, read this after the left.",
            "Left second paragraph, read this next on the left.",
            "Right second paragraph, read this one at the end.",
        ]
        with pymupdf.open() as doc:
            page = doc.new_page(width=640)
            for i, paragraph in enumerate(sections):
                page.insert_text((30 + (i % 2) * 320, 100 + (i // 2) * 90), paragraph)
            doc.set_toc([[1, "A chapter", 1]])
            doc.save(path)
        monkeypatch.setattr(pdfs, "layout_markdown", lambda *_: None)
        doc = pdfs.extract_pdf(path)
        assert [block.text for block in doc.spoken()] == [
            "A chapter", sections[0], sections[2], sections[1], sections[3],
        ]
        assert doc.blocks[0].kind == BlockKind.HEADING

    def test_docling_receives_only_selected_pages(self, tmp_path, monkeypatch):
        import pymupdf

        from echo_app.document import Block, Document
        from echo_app.extractors import docling_ext, pdfs

        path = tmp_path / "mixed.pdf"
        self._create_mixed_pdf(path)
        monkeypatch.setattr(pdfs, "layout_markdown", lambda *_: None)
        monkeypatch.setattr(pdfs, "ocr_page", lambda _: "")

        def mocked_docling(selection):
            with pymupdf.open(selection) as selected:
                assert len(selected) == 3
                assert selected[0].get_text().strip() == ""
                return Document(
                    blocks=[Block(BlockKind.PARAGRAPH, selected[-1].get_text().strip())],
                    source_path=selection,
                    provenance={"backend": "docling"},
                )

        monkeypatch.setattr(docling_ext, "extract_with_docling", mocked_docling)
        doc = extract(path, first_page=2, last_page=4, use_docling=True)
        assert doc.source_path == path
        assert doc.provenance["backend"] == "docling"
        assert doc.as_text() == "Last digital page."
        assert any("2, 3" in warning for warning in doc.provenance["warnings"])

    def test_a_text_pdf_extracts_structure(self, demo_data):
        doc = core.extract_document(demo_data / "america_against_america_sample.pdf")
        assert doc.char_count > 1000
        # "pymupdf" is the lite install's text-layer fallback and equally valid.
        assert doc.provenance["backend"] in ("pymupdf4llm", "pymupdf", "docling")
        assert all(b.page is not None for b in doc.blocks if b.kind != BlockKind.PAGE_ARTIFACT)

    def test_a_page_range_limits_extraction(self, demo_data):
        full = core.extract_document(demo_data / "america_against_america_sample.pdf")
        one = core.extract_document(
            demo_data / "america_against_america_sample.pdf",
            {"first_page": 1, "last_page": 1},
        )
        assert one.char_count <= full.char_count
        assert one.provenance["pages"] == 1

    def test_a_pdf_still_converts_without_the_layout_backend(self, demo_data, monkeypatch):
        """The lite install has no pymupdf4llm (it would drag in onnxruntime), so
        PDFs must fall back to PyMuPDF's own text layer rather than failing."""
        import echo_app.extractors.pdfs as pdfs

        monkeypatch.setattr(pdfs, "layout_markdown", lambda *_a, **_kw: None)
        doc = core.extract_document(demo_data / "america_against_america_sample.pdf")
        assert doc.provenance["backend"] == "pymupdf"
        assert doc.char_count > 1000
        assert core.build_script(doc).chapters  # still narratable

    def test_the_layout_backend_is_recorded_when_present(self, demo_data):
        pytest.importorskip("pymupdf4llm", reason="layout extras not installed")
        doc = core.extract_document(demo_data / "america_against_america_sample.pdf")
        assert doc.provenance["backend"] in ("pymupdf4llm", "docling")

    def test_layout_markdown_returns_none_rather_than_raising_when_absent(self, monkeypatch):
        """A missing optional dependency is a downgrade, not an error."""
        import builtins

        import echo_app.extractors.pdfs as pdfs

        real_import = builtins.__import__

        def no_pymupdf4llm(name, *args, **kwargs):
            if name == "pymupdf4llm":
                raise ImportError("simulated: not installed")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", no_pymupdf4llm)
        assert pdfs.layout_markdown(object(), [0]) is None

    def test_a_scanned_pdf_without_ocr_says_what_to_install(self, demo_data):
        """It must not fail with a bare Tesseract traceback."""
        path = demo_data / "ocr_3_pages.pdf"
        try:
            doc = core.extract_document(path)
        except ValueError as ex:
            assert "OCR" in str(ex) or "Tesseract" in str(ex)
        else:
            # Tesseract is installed here, so OCR should have produced text.
            assert doc.char_count > 0


class TestConstants:
    def test_speed_is_read_as_a_float(self, monkeypatch):
        """The old shared int-only reader silently discarded DEFAULT_SPEED="1.1"."""
        monkeypatch.setenv("DEFAULT_SPEED", "1.1")
        assert ec._get_env_float("DEFAULT_SPEED", 1.25) == pytest.approx(1.1)

    def test_a_non_numeric_value_falls_back(self, monkeypatch):
        monkeypatch.setenv("DEFAULT_SPEED", "quickly")
        assert ec._get_env_float("DEFAULT_SPEED", 1.25) == 1.25

    def test_ints_still_parse(self, monkeypatch):
        monkeypatch.setenv("DEFAULT_CHUNK_SIZE", " 4096 ")
        assert ec._get_env_int("DEFAULT_CHUNK_SIZE", 8000) == 4096

    @pytest.mark.parametrize("raw,expected", [("1", True), ("true", True), ("YES", True), ("0", False), ("no", False)])
    def test_bools_parse(self, monkeypatch, raw, expected):
        monkeypatch.setenv("WRITE_TRANSCRIPT", raw)
        assert ec._get_env_bool("WRITE_TRANSCRIPT", False) is expected

    def test_m4b_is_the_default_format(self):
        assert ec.DEFAULT_FORMAT == "m4b"
