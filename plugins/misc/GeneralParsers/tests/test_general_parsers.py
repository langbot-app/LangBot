from __future__ import annotations

import asyncio
import base64
import codecs
import io
import logging
import struct
import sys
import types
import unittest
import zlib
from importlib.util import find_spec
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for _path in (str(REPO_ROOT), str(TESTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)
logging.disable(logging.CRITICAL)

_TEST_MODULE_NAME = 'test_general_parsers' if __name__ == '__main__' else __name__

PYMUPDF_AVAILABLE = find_spec('pymupdf') is not None or find_spec('fitz') is not None
DOCX_AVAILABLE = find_spec('docx') is not None


def _make_solid_png(width: int, height: int, rgb: tuple[int, int, int] = (20, 120, 220)) -> bytes:
    """Create a valid RGB PNG image using only the Python standard library."""
    raw_row = bytes([0]) + bytes(rgb) * width
    raw = raw_row * height

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack('>I', len(data)) + chunk_type + data + struct.pack('>I', crc)

    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return (
        b'\x89PNG\r\n\x1a\n'
        + _chunk(b'IHDR', ihdr)
        + _chunk(b'IDAT', zlib.compress(raw))
        + _chunk(b'IEND', b'')
    )


def _worker_build_pdf(spec: dict) -> bytes:
    """Build a test PDF inside an isolated worker so PyMuPDF is never imported in the main process."""
    try:
        import pymupdf as fitz
    except ImportError:
        import fitz

    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    text = spec.get('text')
    if text:
        page.insert_textbox(fitz.Rect(36, 36, 576, 400), text, fontsize=11)
    for image_spec in spec.get('images', []):
        rect = fitz.Rect(*image_spec['rect'])
        page.insert_image(rect, stream=image_spec['png_bytes'])
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _worker_render_pymupdf_table(rows: list[list[object]]) -> str:
    """Invoke _pymupdf_table_to_markdown inside an isolated worker to avoid importing PyMuPDF here."""
    from components.general_parsers.parsers.pdf_worker import _pymupdf_table_to_markdown

    class _FakeTable:
        def extract(self):
            return rows

    return _pymupdf_table_to_markdown(_FakeTable())


def _install_optional_dependency_stubs() -> None:
    # Presence is probed without importing: importing the real PyMuPDF here would
    # put its module-level page state into this process, which the isolation
    # tests assert never happens.
    if find_spec('markdown') is None:
        markdown_module = types.ModuleType('markdown')
        markdown_module.markdown = lambda text, extensions=None: text
        sys.modules['markdown'] = markdown_module

    if find_spec('fitz') is None and find_spec('pymupdf') is None:
        sys.modules['fitz'] = types.ModuleType('fitz')


_install_optional_dependency_stubs()


class GeneralParsersConfigTests(unittest.IsolatedAsyncioTestCase):
    def _parser_with_config(self, config: dict | None = None):
        from components.general_parsers.general_parsers import GeneralParsers

        class Plugin:
            called = False

            def get_config(self) -> dict:
                return config or {}

            async def invoke_llm(self, *args, **kwargs):
                self.called = True
                raise AssertionError('vision model should not be invoked')

        plugin = Plugin()
        parser = GeneralParsers()
        parser.plugin = plugin
        return parser, plugin

    async def test_enable_vision_false_suppresses_configured_model(self) -> None:
        from langbot_plugin.api.entities.builtin.rag.models import ParseContext

        parser, plugin = self._parser_with_config({
            'enable_vision': False,
            'vision_llm_model_uuid': 'vision-model',
        })

        result = await parser.parse(
            ParseContext(
                file_content=b'not a real image',
                filename='diagram.png',
                mime_type='image/png',
            )
        )

        self.assertFalse(plugin.called)
        self.assertEqual(result.text, '[图片文件: diagram.png]')
        self.assertFalse(result.metadata['vision_used'])

    async def test_mime_type_overrides_conflicting_filename_extension(self) -> None:
        from langbot_plugin.api.entities.builtin.rag.models import ParseContext

        parser, _ = self._parser_with_config()

        result = await parser.parse(
            ParseContext(
                file_content=b'<html><body><h1>HTML Title</h1><p>Body</p></body></html>',
                filename='wrong.txt',
                mime_type='text/html',
            )
        )

        self.assertEqual(result.metadata['extension'], 'html')
        self.assertEqual(result.metadata['extension_source'], 'mime_type')
        self.assertIn('extension_warning', result.metadata)
        self.assertIn('# HTML Title', result.text)

    async def test_parse_failure_is_reported_in_metadata(self) -> None:
        from langbot_plugin.api.entities.builtin.rag.models import ParseContext

        parser, _ = self._parser_with_config()

        result = await parser.parse(
            ParseContext(
                file_content=b'not a real pdf',
                filename='broken.pdf',
                mime_type='application/pdf',
            )
        )

        self.assertEqual(result.text, '')
        self.assertTrue(result.metadata['parser_failed'])
        self.assertIn('parse_error', result.metadata)

    async def test_section_content_includes_heading_for_langrag_indexing(self) -> None:
        from langbot_plugin.api.entities.builtin.rag.models import ParseContext

        parser, _ = self._parser_with_config()

        result = await parser.parse(
            ParseContext(
                file_content=b'<html><body><h2>Structured Output</h2><p>Body text</p></body></html>',
                filename='doc.html',
                mime_type='text/html',
            )
        )

        self.assertEqual(result.sections[0].heading, 'Structured Output')
        self.assertEqual(result.sections[0].level, 2)
        self.assertTrue(result.sections[0].content.startswith('Structured Output\n'))
        self.assertIn('Body text', result.sections[0].content)

    async def test_utf8_bom_markdown_first_heading_is_split_into_section(self) -> None:
        from langbot_plugin.api.entities.builtin.rag.models import ParseContext

        parser, _ = self._parser_with_config()
        payload = codecs.BOM_UTF8 + '# 首行标题\n\n正文内容\n'.encode('utf-8')

        for filename, mime_type in (('bom.md', 'text/markdown'), ('bom.txt', 'text/plain')):
            result = await parser.parse(
                ParseContext(
                    file_content=payload,
                    filename=filename,
                    mime_type=mime_type,
                )
            )
            self.assertFalse(result.text.startswith('\ufeff'))
            self.assertEqual(result.sections[0].heading, '首行标题')
            self.assertEqual(result.sections[0].level, 1)
            self.assertIn('正文内容', result.sections[0].content)

    def test_split_sections_skips_fenced_code_blocks_and_preserves_page_numbers(self) -> None:
        from components.general_parsers.general_parsers import GeneralParsers

        text = (
            '<!-- PAGE:1 -->\n'
            '# Intro\n'
            'Before code\n'
            '```python\n'
            '# comment inside backtick fence\n'
            '1. numbered line inside fence\n'
            '```\n'
            '~~~\n'
            '## heading inside tilde fence\n'
            '~~~\n'
            '<!-- PAGE:2 -->\n'
            '## Real Next Section\n'
            'Page two body\n'
        )

        sections = GeneralParsers._split_sections(text, 'sample.pdf', track_pages=True)

        self.assertEqual([s.heading for s in sections], ['Intro', 'Real Next Section'])
        self.assertEqual([s.level for s in sections], [1, 2])
        self.assertEqual([s.page for s in sections], [1, 2])
        self.assertIn('# comment inside backtick fence', sections[0].content)
        self.assertIn('## heading inside tilde fence', sections[0].content)
        self.assertIn('Page two body', sections[1].content)

    def test_split_sections_preserves_ordered_lists_and_splits_real_numbered_sections(self) -> None:
        from components.general_parsers.general_parsers import GeneralParsers

        tight_list_doc = (
            '# Setup\n'
            'Follow these steps:\n'
            '1. Install dependencies\n'
            '2. Run unit tests\n'
            '3. Deploy service\n'
            'Done.\n'
        )
        tight_sections = GeneralParsers._split_sections(tight_list_doc, 'setup.txt')
        self.assertEqual([s.heading for s in tight_sections], ['Setup'])
        self.assertIn('1. Install dependencies', tight_sections[0].content)
        self.assertIn('3. Deploy service', tight_sections[0].content)

        loose_list_doc = (
            '# Checklist\n\n'
            '1. Verify configuration\n\n'
            '2. Check logs\n\n'
            '3. Restart worker\n'
        )
        loose_sections = GeneralParsers._split_sections(loose_list_doc, 'checklist.txt')
        self.assertEqual([s.heading for s in loose_sections], ['Checklist'])

        numbered_sections_doc = (
            '1. Overview\n'
            'This document describes the architecture.\n\n'
            '2. Implementation\n'
            'The worker runs in an isolated process.\n'
        )
        numbered_sections = GeneralParsers._split_sections(numbered_sections_doc, 'spec.txt')
        self.assertEqual([s.heading for s in numbered_sections], ['1. Overview', '2. Implementation'])
        self.assertEqual([s.level for s in numbered_sections], [1, 1])


class HtmlParserTests(unittest.IsolatedAsyncioTestCase):
    async def test_nested_html_preserves_headings_and_markdown_tables(self) -> None:
        from components.general_parsers.parsers.html_text import parse_html

        html = b'''
        <html><body>
          <main><section>
            <h1>Title</h1>
            <p>Intro paragraph</p>
            <table><tr><th>A</th></tr><tr><td>B</td></tr></table>
          </section></main>
        </body></html>
        '''

        text, metadata = await parse_html(html, 'nested.html')

        self.assertIn('# Title', text)
        self.assertIn('Intro paragraph', text)
        self.assertIn('| A |', text)
        self.assertIn('| --- |', text)
        self.assertIn('| B |', text)
        self.assertLess(text.index('# Title'), text.index('Intro paragraph'))
        self.assertLess(text.index('Intro paragraph'), text.index('| A |'))
        self.assertFalse(metadata['has_images'])

    async def test_html_uses_detected_encoding(self) -> None:
        from components.general_parsers.parsers.html_text import parse_html

        html = '<html><body><p>中文内容</p></body></html>'.encode('gbk')

        text, _ = await parse_html(html, 'gbk.html')

        self.assertIn('中文内容', text)

    async def test_inline_image_vision_failure_keeps_text_and_placeholder(self) -> None:
        from components.general_parsers.parsers.html_text import parse_html

        async def failing_vision(image_b64: str, prompt: str) -> str:
            raise RuntimeError('vision service unavailable')

        html = b'''
        <html><body>
          <p>before <img src="data:image/png;base64,AAAA" alt="diagram"> after</p>
        </body></html>
        '''

        text, metadata = await parse_html(html, 'image.html', invoke_vision=failing_vision)

        self.assertIn('before', text)
        self.assertIn('[图片: HTML图片1]', text)
        self.assertIn('diagram', text)
        self.assertIn('after', text)
        self.assertFalse(metadata['vision_used'])
        self.assertEqual(metadata['vision_tasks_count'], 1)
        self.assertEqual(metadata['vision_images_described_count'], 0)
        self.assertEqual(metadata['vision_failed_count'], 1)

    async def test_html_removes_noscript_and_svg_and_runs_vision_concurrently(self) -> None:
        from components.general_parsers.parsers.html_text import parse_html

        in_flight = 0
        max_in_flight = 0
        seen: list[str] = []

        async def concurrent_vision(image_b64: str, prompt: str) -> str:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.sleep(0.05)
                seen.append(image_b64)
                return f'desc-{image_b64}'
            finally:
                in_flight -= 1

        img_tags = ''.join(
            f'<img src="data:image/png;base64,IMG{i}" alt="pic{i}">'
            for i in range(1, 7)
        )
        html = (
            '<html><body>'
            '<noscript>JavaScript required<img src="data:image/png;base64,NOSCRIPT"></noscript>'
            '<svg><title>Icon</title><text>SVG Noise</text></svg>'
            f'<p>Main body</p>{img_tags}'
            '</body></html>'
        ).encode('utf-8')

        text, metadata = await parse_html(html, 'clean.html', invoke_vision=concurrent_vision)

        self.assertIn('Main body', text)
        self.assertNotIn('JavaScript required', text)
        self.assertNotIn('SVG Noise', text)
        self.assertNotIn('NOSCRIPT', seen)
        self.assertEqual(metadata['images_count'], 6)
        self.assertEqual(metadata['vision_tasks_count'], 6)
        self.assertEqual(metadata['vision_images_described_count'], 6)
        self.assertEqual(metadata['vision_failed_count'], 0)
        self.assertTrue(metadata['vision_used'])
        self.assertGreater(max_in_flight, 1)
        self.assertLessEqual(max_in_flight, 5)
        for i in range(1, 7):
            self.assertIn(f'[图片描述: desc-IMG{i}]', text)


class ImageParserTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_image_vision_failure_returns_placeholder(self) -> None:
        from components.general_parsers.parsers.image import parse_image

        async def failing_vision(image_b64: str, prompt: str) -> str:
            raise RuntimeError('vision service unavailable')

        text, metadata = await parse_image(b'image bytes', 'photo.png', invoke_vision=failing_vision)

        self.assertEqual(text, '[图片文件: photo.png]')
        self.assertFalse(metadata['vision_used'])
        self.assertEqual(metadata['vision_tasks_count'], 1)
        self.assertEqual(metadata['vision_images_described_count'], 0)
        self.assertEqual(metadata['vision_failed_count'], 1)


class PdfVisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_pdf_vision_task_failures_are_counted_without_losing_successes(self) -> None:
        from components.general_parsers.parsers.pdf import _process_vision_tasks

        async def mixed_vision(image_b64: str, prompt: str) -> str:
            if image_b64 == 'fail':
                raise RuntimeError('vision service unavailable')
            return 'recognized diagram'

        text, stats = await _process_vision_tasks(
            '<!-- PAGE:1 -->\n[图片: 第1页-图片1]\n\n<!-- PAGE:2 -->\n',
            [
                {
                    'type': 'embedded_image',
                    'page': 1,
                    'img_idx': 0,
                    'image_b64': 'ok',
                    'placeholder': '[图片: 第1页-图片1]',
                },
                {
                    'type': 'scanned_page',
                    'page': 2,
                    'image_b64': 'fail',
                },
            ],
            mixed_vision,
        )

        self.assertIn('[图片描述: recognized diagram]', text)
        self.assertEqual(stats['vision_images_described_count'], 1)
        self.assertEqual(stats['vision_scanned_pages_count'], 0)
        self.assertEqual(stats['vision_failed_count'], 1)

    @unittest.skipUnless(PYMUPDF_AVAILABLE, 'PyMuPDF is not installed')
    async def test_scanned_pdf_enqueues_only_scanned_page_task(self) -> None:
        from components.general_parsers.isolated_process import run_isolated
        from components.general_parsers.parsers.pdf import PDF_WORKER_REFERENCE, parse_pdf

        pdf_bytes = await run_isolated(
            f'{_TEST_MODULE_NAME}:_worker_build_pdf',
            {
                'images': [
                    {
                        'rect': (0, 0, 612, 792),
                        'png_bytes': _make_solid_png(200, 200),
                    },
                ],
            },
            timeout=60,
            name='build scanned pdf',
        )

        extracted = await run_isolated(
            PDF_WORKER_REFERENCE,
            pdf_bytes,
            True,
            timeout=60,
            name='extract scanned pdf',
        )
        self.assertTrue(extracted['metadata']['has_scanned_pages'])
        self.assertEqual(extracted['metadata']['scanned_pages'], [1])
        self.assertEqual(len(extracted['vision_tasks']), 1)
        self.assertEqual(extracted['vision_tasks'][0]['type'], 'scanned_page')
        self.assertNotIn('[图片:', extracted['text'])

        calls = 0

        async def counting_vision(image_b64: str, prompt: str) -> str:
            nonlocal calls
            calls += 1
            return 'OCR page content'

        text, metadata = await parse_pdf(pdf_bytes, 'scanned.pdf', invoke_vision=counting_vision)
        self.assertEqual(calls, 1)
        self.assertIn('OCR page content', text)
        self.assertEqual(metadata['vision_tasks_count'], 1)
        self.assertEqual(metadata['vision_scanned_pages_count'], 1)
        self.assertEqual(metadata['vision_images_described_count'], 0)

    @unittest.skipUnless(PYMUPDF_AVAILABLE, 'PyMuPDF is not installed')
    async def test_non_scanned_pdf_skips_tiny_icons_in_vision_queue(self) -> None:
        from components.general_parsers.isolated_process import run_isolated
        from components.general_parsers.parsers.pdf import PDF_WORKER_REFERENCE

        long_body = ' '.join(f'paragraph{i}' for i in range(60))
        small_png = _make_solid_png(32, 32, rgb=(255, 0, 0))
        large_png = _make_solid_png(128, 128, rgb=(0, 200, 0))
        pdf_bytes = await run_isolated(
            f'{_TEST_MODULE_NAME}:_worker_build_pdf',
            {
                'text': long_body,
                'images': [
                    {'rect': (36, 420, 68, 452), 'png_bytes': small_png},
                    {'rect': (100, 420, 228, 548), 'png_bytes': large_png},
                ],
            },
            timeout=60,
            name='build mixed pdf',
        )

        extracted = await run_isolated(
            PDF_WORKER_REFERENCE,
            pdf_bytes,
            True,
            timeout=60,
            name='extract mixed pdf',
        )
        self.assertFalse(extracted['metadata']['has_scanned_pages'])
        self.assertEqual(len(extracted['metadata']['images']), 2)
        self.assertEqual(len(extracted['vision_tasks']), 1)
        self.assertEqual(extracted['vision_tasks'][0]['type'], 'embedded_image')
        queued_idx = extracted['vision_tasks'][0]['img_idx']
        queued_meta = extracted['metadata']['images'][queued_idx]
        self.assertGreaterEqual(queued_meta['width'], 64)
        self.assertGreaterEqual(queued_meta['height'], 64)

    @unittest.skipUnless(PYMUPDF_AVAILABLE, 'PyMuPDF is not installed')
    async def test_pymupdf_table_to_markdown_escapes_newlines_and_pipes(self) -> None:
        from components.general_parsers.isolated_process import run_isolated

        md = await run_isolated(
            f'{_TEST_MODULE_NAME}:_worker_render_pymupdf_table',
            [
                ['Col A\nSub', 'Col | B'],
                ['line1\r\nline2', 'left | right'],
            ],
            timeout=60,
            name='render pdf table',
        )

        lines = md.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0], r'| Col A Sub | Col \| B |')
        self.assertEqual(lines[2], r'| line1 line2 | left \| right |')


class DocxParserTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(DOCX_AVAILABLE, 'python-docx is not installed')
    async def test_docx_chinese_headings_table_escaping_and_concurrent_vision(self) -> None:
        from docx import Document
        from docx.enum.style import WD_STYLE_TYPE
        from docx.shared import Inches

        from components.general_parsers.parsers.docx import parse_docx

        doc = Document()
        doc.styles.add_style('标题 1', WD_STYLE_TYPE.PARAGRAPH)
        doc.styles.add_style('标题 2', WD_STYLE_TYPE.PARAGRAPH)
        doc.add_paragraph('项目概述', style='标题 1')
        doc.add_paragraph('架构细节', style='标题 2')

        table = doc.add_table(rows=2, cols=2)
        table.cell(0, 0).text = '字段\n名称'
        table.cell(0, 1).text = '类型 | 约束'
        table.cell(1, 0).text = 'a\r\nb'
        table.cell(1, 1).text = 'x | y'

        png_bytes = _make_solid_png(16, 16)
        for _ in range(6):
            doc.add_picture(io.BytesIO(png_bytes), width=Inches(0.5))

        buf = io.BytesIO()
        doc.save(buf)

        in_flight = 0
        max_in_flight = 0
        call_index = 0

        async def concurrent_vision(image_b64: str, prompt: str) -> str:
            nonlocal in_flight, max_in_flight, call_index
            self.assertTrue(base64.b64decode(image_b64).startswith(b'\x89PNG'))
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            call_index += 1
            my_id = call_index
            try:
                await asyncio.sleep(0.05)
                return f'docx-img-{my_id}'
            finally:
                in_flight -= 1

        text, metadata = await parse_docx(buf.getvalue(), 'cn.docx', invoke_vision=concurrent_vision)

        self.assertIn('# 项目概述', text)
        self.assertIn('## 架构细节', text)
        self.assertIn(r'| 字段 名称 | 类型 \| 约束 |', text)
        self.assertIn(r'| a b | x \| y |', text)
        self.assertEqual(metadata['images_count'], 6)
        self.assertEqual(metadata['vision_tasks_count'], 6)
        self.assertEqual(metadata['vision_images_described_count'], 6)
        self.assertEqual(metadata['vision_failed_count'], 0)
        self.assertTrue(metadata['vision_used'])
        self.assertGreater(max_in_flight, 1)
        self.assertLessEqual(max_in_flight, 5)


class UtilsTests(unittest.TestCase):
    def test_count_words_counts_latin_words_and_cjk_characters(self) -> None:
        from components.general_parsers.utils import count_words

        self.assertEqual(count_words("hello world 中国"), 4)
        self.assertEqual(count_words("O'Reilly co-op"), 2)

    def test_decode_text_handles_utf8_utf16_and_utf32_boms(self) -> None:
        from components.general_parsers.utils import decode_text

        self.assertEqual(decode_text(codecs.BOM_UTF8 + '# 标题\n正文'.encode('utf-8')), '# 标题\n正文')
        self.assertEqual(decode_text('# 标题\n正文'.encode('utf-16')), '# 标题\n正文')
        self.assertEqual(
            decode_text(codecs.BOM_UTF16_BE + '# 标题'.encode('utf-16-be')),
            '# 标题',
        )
        self.assertEqual(decode_text('# 标题\n正文'.encode('utf-32')), '# 标题\n正文')
        self.assertEqual(
            decode_text(codecs.BOM_UTF32_BE + '# 标题'.encode('utf-32-be')),
            '# 标题',
        )

    def test_escape_markdown_table_cell(self) -> None:
        from components.general_parsers.utils import escape_markdown_table_cell

        self.assertEqual(escape_markdown_table_cell(None), '')
        self.assertEqual(escape_markdown_table_cell('a\r\nb\nc\rd'), 'a b c d')
        self.assertEqual(escape_markdown_table_cell('left | right'), r'left \| right')


if __name__ == '__main__':
    unittest.main()
