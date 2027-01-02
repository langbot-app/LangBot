from __future__ import annotations

import base64
import io
import struct
import unittest
import zipfile
import zlib
from importlib.util import find_spec

from components.knowledge_engine.isolated_process import run_isolated
from components.knowledge_engine.parser import FileParser, split_sections
from components.knowledge_engine.parsers.pdf import _process_vision_tasks

PYMUPDF_AVAILABLE = find_spec("pymupdf") is not None or find_spec("fitz") is not None
DOCX_AVAILABLE = find_spec("docx") is not None


def _make_solid_png(width: int, height: int, rgb: tuple[int, int, int] = (20, 120, 220)) -> bytes:
    raw_row = bytes([0]) + bytes(rgb) * width
    raw = raw_row * height

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


def _worker_build_pdf(spec: dict) -> bytes:
    try:
        import pymupdf as fitz
    except ImportError:
        import fitz

    doc = fitz.open()
    for page_spec in spec.get("pages", [{"text": "Hello LangRAG PDF"}]):
        page = doc.new_page(width=612, height=792)
        if page_spec.get("title"):
            page.insert_text((72, 72), page_spec["title"], fontsize=24)
        if page_spec.get("text"):
            page.insert_text((72, 120), page_spec["text"], fontsize=12)
        if page_spec.get("image"):
            page.insert_image(fitz.Rect(72, 160, 272, 360), stream=page_spec["image"])
        if page_spec.get("table"):
            for y in (400, 430, 460):
                page.draw_line((72, y), (272, y))
            for x in (72, 172, 272):
                page.draw_line((x, 400), (x, 460))
            for y, row in zip((420, 450), (("Gate", "Time"), ("A7", "19:30"))):
                for x, cell in zip((82, 182), row):
                    page.insert_text((x, y), cell, fontsize=12)
    return doc.tobytes()


class LangRAGBuiltinParserTests(unittest.IsolatedAsyncioTestCase):
    async def test_html_table_and_headings_to_markdown(self):
        html = b"""<html><body>
        <script>alert(1)</script>
        <h1>Parser Golden Case</h1>
        <table><tr><th>Parser field</th><th>Golden value</th></tr>
        <tr><td>LangRAG</td><td>aurora-parser-rag-9137</td></tr></table>
        <p>Summary paragraph.</p>
        </body></html>"""
        result = await FileParser().parse_document(html, "golden.html", mime_type="text/html")
        self.assertIn("# Parser Golden Case", result.text)
        self.assertIn("| Parser field | Golden value |", result.text)
        self.assertIn("| LangRAG | aurora-parser-rag-9137 |", result.text)
        self.assertNotIn("alert(1)", result.text)
        self.assertEqual(len(result.sections), 1)
        self.assertEqual(result.sections[0].heading, "Parser Golden Case")

    async def test_html_table_row_headers_stay_with_their_values(self):
        pricing = """<table>
        <thead><tr><td></td><th scope="col">Basic</th><th scope="col">Pro</th></tr></thead>
        <tbody><tr><th scope="row">Price</th><td>$10</td><td>$25</td></tr>
        <tr><th scope="row">Storage</th><td>5 GB</td><td>100 GB</td></tr></tbody></table>"""
        product = """<table>
        <tr><th>Name</th><td>Widget</td></tr>
        <tr><th colspan="2">Specs</th></tr>
        <tr><th>Weight</th><td>2 kg</td></tr></table>"""
        for html, expected_html, expected_index in (
            (
                pricing,
                "|  | Basic | Pro |\n| --- | --- | --- |\n| Price | $10 | $25 |\n| Storage | 5 GB | 100 GB |",
                "| Basic | Pro\n--- | --- | ---\nPrice | $10 | $25\nStorage | 5 GB | 100 GB",
            ),
            (
                product,
                "| Name | Widget |\n| --- | --- |\n| Specs |  |\n| Weight | 2 kg |",
                "Name | Widget\n--- | ---\nSpecs | \nWeight | 2 kg",
            ),
        ):
            with self.subTest(expected=expected_html):
                parsed = await FileParser().parse_document(html.encode(), "table.html", mime_type="text/html")
                self.assertEqual(parsed.text, expected_html)
                # Markdown files can hold the same table as raw HTML.
                self.assertEqual(await FileParser().markdown_index_text(html), expected_index)

    async def test_html_table_with_wider_body_pads_header(self):
        html = """<table>
        <tr><th colspan="2">Specs</th></tr>
        <tr><th>Weight</th><td>2 kg</td></tr></table>"""
        parser = FileParser()
        parsed = await parser.parse_document(html.encode(), "table.html", mime_type="text/html")
        self.assertEqual(parsed.text, "| Specs |  |\n| --- | --- |\n| Weight | 2 kg |")
        self.assertEqual(
            await parser.markdown_index_text(html),
            "Specs | \n--- | ---\nWeight | 2 kg",
        )

    async def test_markdown_preserves_source_and_splits_sections_outside_code_fences(self):
        md = "# Intro\n\n```python\n# not a heading\n```\n\n## Details\nBody text\n"
        result = await FileParser().parse_document(md.encode("utf-8"), "guide.md", mime_type="text/markdown")
        self.assertEqual(result.text, md)
        self.assertEqual([s.heading for s in result.sections], ["Intro", "Details"])

    async def test_image_parser_with_and_without_vision(self):
        png = _make_solid_png(80, 80)
        parser = FileParser()
        no_vision = await parser.parse_document(png, "diagram.png", mime_type="image/png")
        self.assertEqual(no_vision.text, "[图片文件: diagram.png]")
        self.assertFalse(no_vision.metadata["vision_used"])

        async def fake_vision(b64: str, prompt: str) -> str:
            self.assertEqual(base64.b64decode(b64), png)
            return "<think>reasoning</think>Architecture diagram showing LangRAG."

        with_vision = await parser.parse_document(
            png, "diagram.png", mime_type="image/png", invoke_vision=fake_vision
        )
        self.assertEqual(with_vision.text, "Architecture diagram showing LangRAG.")
        self.assertTrue(with_vision.metadata["vision_used"])

    async def test_doc_raises_not_implemented(self):
        with self.assertRaises(NotImplementedError):
            await FileParser().parse_document(b"legacy doc", "old.doc")
        self.assertIsNone(await FileParser().parse(b"legacy doc", "old.doc"))

    @unittest.skipUnless(DOCX_AVAILABLE, "python-docx not installed")
    async def test_docx_without_its_extension_is_recognized(self):
        from docx import Document

        document = Document()
        document.add_paragraph("Release notes body")
        buf = io.BytesIO()
        document.save(buf)
        # A version number in the name looks like an unknown extension.
        for name in ("Release notes", "Product V3.0 release notes"):
            for mime_type in ("", "application/octet-stream"):
                with self.subTest(name=name, mime_type=mime_type):
                    result = await FileParser().parse_document(buf.getvalue(), name, mime_type=mime_type)
                    self.assertIn("Release notes body", result.text)
                    self.assertEqual(result.metadata["extension"], "docx")
                    self.assertEqual(result.metadata["extension_source"], "content")

    async def test_unrecognized_binary_is_rejected_but_text_is_kept(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("xl/workbook.xml", "<workbook/>")
        for content in (archive.getvalue(), b"PK\x03\x04\x00broken", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1\x00\x00"):
            with self.subTest(content=content[:8]):
                with self.assertRaisesRegex(ValueError, "file extension"):
                    await FileParser().parse_document(content, "Product V3.0")
        for content in ("plain 文本".encode(), "plain 文本".encode("utf-16")):
            result = await FileParser().parse_document(content, "notes.log")
            self.assertEqual(result.text, "plain 文本")
        # A Unicode signature marks the file as text even if it contains NUL.
        result = await FileParser().parse_document("one\x00two".encode("utf-16"), "notes.log")
        self.assertEqual(result.text, "one\x00two")

    @unittest.skipUnless(DOCX_AVAILABLE, "python-docx not installed")
    async def test_docx_headings_tables_and_vision_images(self):
        from docx import Document

        doc = Document()
        doc.add_heading("Release Notes", level=1)
        doc.add_paragraph("Key highlights.")
        tbl = doc.add_table(rows=2, cols=2)
        tbl.rows[0].cells[0].text = "Feature"
        tbl.rows[0].cells[1].text = "Status"
        tbl.rows[1].cells[0].text = "Builtin Parser"
        tbl.rows[1].cells[1].text = "Ready"
        buf = io.BytesIO()
        doc.save(buf)

        result = await FileParser().parse_document(
            buf.getvalue(),
            "notes.docx",
            mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        self.assertIn("# Release Notes", result.text)
        self.assertIn("| Feature | Status |", result.text)
        self.assertIn("| Builtin Parser | Ready |", result.text)
        self.assertTrue(result.metadata["has_tables"])
        self.assertEqual(result.sections[0].heading, "Release Notes")

    @unittest.skipUnless(DOCX_AVAILABLE, "python-docx not installed")
    async def test_docx_keeps_text_in_content_controls_and_tracked_insertions(self):
        from docx import Document
        from docx.oxml import parse_xml
        from docx.oxml.ns import nsdecls

        def run(text):
            return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'

        def control(content, properties=""):
            return f"<w:sdt><w:sdtPr>{properties}</w:sdtPr><w:sdtContent>{content}</w:sdtContent></w:sdt>"

        def cell(text):
            return f"<w:tc><w:p>{run(text)}</w:p></w:tc>"

        toc = '<w:docPartObj><w:docPartGallery w:val="Table of Contents"/></w:docPartObj>'
        blocks = (
            control(f"<w:p>{run('Contents 3')}</w:p>", toc),
            control(f"<w:p>{run('Contract no. 17')}</w:p>"),
            f"<w:p>{run('Customer: ')}{control(run('Ana'))}</w:p>",
            f"<w:p>{run('Pay within ')}<w:del><w:r><w:delText>30</w:delText></w:r></w:del>"
            f"<w:ins>{run('14')}</w:ins>{run(' days.')}</w:p>",
            f'<w:p>{run("Signed on ")}<w:fldSimple w:instr="DATE">{run("May 2")}</w:fldSimple></w:p>',
            f"<w:tbl><w:tr>{cell('Item')}{cell('Price')}</w:tr>"
            + control(f"<w:tr>{cell('Desk')}{control(cell('120'))}</w:tr>")
            + "</w:tbl>",
        )
        doc = Document()
        for block in blocks:
            element = parse_xml(f"<w:body {nsdecls('w')}>{block}</w:body>")[0]
            doc.element.body.insert(len(doc.element.body) - 1, element)
        buf = io.BytesIO()
        doc.save(buf)

        result = await FileParser().parse_document(buf.getvalue(), "contract.docx")

        self.assertEqual(
            result.text,
            "Contract no. 17\nCustomer: Ana\nPay within 14 days.\nSigned on May 2\n\n"
            "| Item | Price |\n| --- | --- |\n| Desk | 120 |",
        )

    @unittest.skipUnless(PYMUPDF_AVAILABLE, "PyMuPDF not installed")
    async def test_pdf_isolated_worker_headings_pages_and_scanned_ocr(self):
        png = _make_solid_png(120, 120)
        pdf_bytes = await run_isolated(
            f"{__name__}:_worker_build_pdf",
            {
                "pages": [
                    {"title": "Quarterly Report", "text": "Revenue grew strongly across regions."},
                    {"image": png},
                ]
            },
            name="test pdf builder",
        )

        async def fake_vision(b64: str, prompt: str) -> str:
            return "Scanned page appendix text"

        result = await FileParser().parse_document(
            pdf_bytes, "report.pdf", mime_type="application/pdf", invoke_vision=fake_vision
        )
        self.assertIn("Quarterly Report", result.text)
        self.assertIn("Revenue grew strongly", result.text)
        self.assertIn("Scanned page appendix text", result.text)
        self.assertEqual(result.metadata["page_count"], 2)
        self.assertTrue(result.metadata["has_scanned_pages"])
        self.assertTrue(result.metadata["vision_used"])
        self.assertNotIn("<!-- PAGE:", result.text)

    @unittest.skipUnless(PYMUPDF_AVAILABLE, "PyMuPDF not installed")
    async def test_pdf_ocr_keeps_native_text_tables_and_image_links_on_their_pages(self):
        png = _make_solid_png(120, 120)
        pages = [
            {"text": "Opening page"},
            {"text": "Ticket P42", "image": png, "table": True},
            {},
            {"image": png},
            {},
            {"text": "Closing page"},
        ]
        pdf = await run_isolated(f"{__name__}:_worker_build_pdf", {"pages": pages}, name="test pdf builder")
        links = [f"![](kb-image:art_{digit * 32})" for digit in "ab"]
        prepared = "\f".join(["Opening page", links[0], "", links[1], "", "Closing page"])

        async def vision(b64: str, prompt: str) -> str:
            return "Scanned illustration"

        result = await FileParser().parse_document(pdf, "tickets.pdf", invoke_vision=vision, prepared_markdown=prepared)
        self.assertEqual(result.metadata["scanned_pages"], [2, 4])
        self.assertEqual(result.metadata["vision_scanned_pages_count"], 2)
        self.assertEqual([s.page for s in result.sections], [1, 2, 3, 4, 5, 6])
        first, ticket, blank, scan, gap, last = [s.content for s in result.sections]
        self.assertEqual((first, blank, gap, last), ("Opening page", "", "", "Closing page"))
        self.assertIn("Ticket P42", ticket)
        self.assertIn("| Gate | Time |", ticket)
        self.assertIn("| A7 | 19:30 |", ticket)
        self.assertTrue(ticket.endswith("Scanned illustration\n\n" + links[0]))
        self.assertEqual(scan, "Scanned illustration\n\n" + links[1])

    async def test_pdf_ocr_inserts_image_only_pages_across_blank_gaps(self):
        native = "<!-- PAGE:2 -->\nFirst\n\nSecond\n\n<!-- PAGE:6 -->\nLast"
        tasks = [{"type": "scanned_page", "page": n, "image_b64": str(n)} for n in (1, 4, 7)]

        async def vision(b64: str, prompt: str) -> str:
            return f"Scan {b64}"

        text, _ = await _process_vision_tasks(native, tasks, vision)
        self.assertEqual(
            text,
            "<!-- PAGE:1 -->\nScan 1\n\n<!-- PAGE:2 -->\nFirst\n\nSecond\n\n"
            "<!-- PAGE:4 -->\nScan 4\n\n<!-- PAGE:6 -->\nLast\n\n<!-- PAGE:7 -->\nScan 7",
        )

    async def test_pdf_ocr_deduplicates_page_text_and_preserves_it_on_failure(self):
        task = {"type": "scanned_page", "page": 2, "image_b64": "fixture"}
        prefix = "<!-- PAGE:1 -->\nBefore\n\n<!-- PAGE:2 -->\n"
        suffix = "\n\n<!-- PAGE:3 -->\nAfter"
        for ocr, expected in [
            ("Ticket P42", "Ticket P42"),
            ("P42", "Ticket P42"),
            ("Gate A7\nTicket P42", "Gate A7\nTicket P42"),
            ("Gate A7", "Ticket P42\n\nGate A7"),
            ("", "Ticket P42"),
            (None, "Ticket P42"),
        ]:
            async def vision(b64: str, prompt: str) -> str:
                if ocr is None:
                    raise RuntimeError("OCR unavailable")
                return ocr

            with self.subTest(ocr=ocr):
                text, stats = await _process_vision_tasks(prefix + "Ticket P42" + suffix, [task], vision)
                self.assertEqual(text, prefix + expected + suffix)
                self.assertEqual(stats["vision_failed_count"], int(ocr is None))

    def test_incomplete_heading_does_not_consume_next_section(self):
        for prefix in ("#", "1.", "2.1", "Chapter 1:"):
            for newline in ("\n", "\r\n"):
                with self.subTest(prefix=prefix, newline=newline):
                    text = newline.join([prefix, "", "## Details", "Body"])
                    sections = split_sections(text, "guide.md")
                    self.assertEqual(sections[0].content, prefix)
                    self.assertEqual(sections[1].heading, "Details")
                    self.assertEqual(sections[1].level, 2)

    def test_split_sections_chinese_and_numbered_headings(self):
        text = "第一章 总则\n第一条说明。\n\n第一节 范围\n适用范围。\n"
        sections = split_sections(text, "policy.txt")
        self.assertEqual([s.heading for s in sections], ["第一章 总则", "第一节 范围"])
        self.assertEqual([s.level for s in sections], [1, 2])
