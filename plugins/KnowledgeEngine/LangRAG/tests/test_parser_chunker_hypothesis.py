import asyncio
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from docx import Document
from hypothesis import assume, example, given, settings, strategies as st
import pymupdf as fitz

from components.knowledge_engine.chunker import changed_chunks, chunk_text
from components.knowledge_engine.parser import FileParser


class ParserTests(unittest.IsolatedAsyncioTestCase):
    async def test_binary_documents_in_memory(self):
        doc = fitz.open()
        page = doc.new_page(width=240, height=240)
        page.insert_text((10, 120), "Page one", fontsize=12)
        pdf = io.BytesIO(doc.tobytes())
        doc.close()

        document = Document()
        document.add_paragraph('第一段')
        document.add_paragraph('Second paragraph')
        docx = io.BytesIO()
        document.save(docx)

        parser = FileParser()
        with tempfile.TemporaryDirectory() as scratch, patch.object(tempfile, 'tempdir', scratch):
            for name, raw, expected in [
                ('book.PDF', pdf.getvalue(), 'Page one'),
                ('notes.docx', docx.getvalue(), '第一段\nSecond paragraph'),
                ('empty.pdf', b'', None),
                ('empty.docx', b'', None),
                ('partial.pdf', pdf.getvalue()[:12], None),
                ('partial.docx', docx.getvalue()[:12], None),
                ('draft.pdf', b'Unfinished draft', None),
                ('draft.docx', b'Unfinished draft', None),
            ]:
                with self.subTest(name=name):
                    self.assertEqual(await parser.parse(raw, name), expected)
                    self.assertEqual(list(Path(scratch).iterdir()), [])

    async def test_text_encodings(self):
        parser = FileParser()
        for text, encoding in [
            ('这是一个用于知识库测试的中文文档，里面包含各种常见的汉字。', 'gbk'),
            ('これは日本語で書かれた文書です。東京には電車がたくさん走っています。', 'shift_jis'),
            ('東京，上海', 'utf-16'),
            ('Résumé', 'utf-8-sig'),
        ]:
            for name, source, expected in [
                ('notes.TXT', text, text),
                ('notes.md', '# ' + text, '# ' + text),
                ('notes.html', '<p>' + text + '</p>', text),
                ('notes.csv', 'name\n' + text, 'name\n' + text),
                ('notes.unknown', text, text),
            ]:
                with self.subTest(name=name, encoding=encoding):
                    self.assertEqual(await parser.parse(source.encode(encoding), name), expected)

    async def test_markdown_retains_source_formatting(self):
        source = '# 星港\n\n**末班车** [时刻表](timetable.md)\n\n```txt\n22:35\n```'
        self.assertEqual(await FileParser().parse(source.encode(), 'train.md'), source)

    async def test_empty_files_and_incomplete_markup(self):
        parser = FileParser()
        for suffix in ['txt', 'md', 'html', 'csv', 'unknown', 'epub']:
            with self.subTest(suffix=suffix):
                self.assertEqual(await parser.parse(b'', f'empty.{suffix}'), '')
        self.assertEqual(await parser.parse(b'<body><p>Still readable', 'draft.html'), 'Still readable')

    async def test_mixed_encoding_preserves_readable_text(self):
        parser = FileParser()
        for payload in (b'caf\xe9 and caf\xc3\xa9', b'\xed\xa0\x80'):
            for suffix in ('txt', 'md', 'csv'):
                with self.subTest(payload=payload, suffix=suffix):
                    parsed = await parser.parse(b'begin ' + payload + b' end', f'mixed.{suffix}')
                    self.assertTrue(parsed.startswith('begin ') and parsed.endswith(' end'))
                    self.assertEqual(parsed.encode('utf-8').decode('utf-8'), parsed)

    async def test_concurrent_documents_round_trip_independently(self):
        parser = FileParser()
        documents = ['東京。' * 50, 'a' * 8192, 'one\x00two']
        parsed = await asyncio.gather(*(parser.parse(doc.encode(), 'same.txt') for doc in documents))
        for source, result in zip(documents, parsed, strict=True):
            self.assertEqual(''.join(chunk_text(result, 64, 0)), source)


# Weight separators alongside arbitrary Unicode so examples exercise both
# semantic splitting and the character fallback.
documents = st.lists(
    st.one_of(st.text(max_size=12), st.sampled_from(['\n\n', '\n', '。', '；', '，', '. ', ' '])), max_size=24
).map(''.join)


class TextRoundTripTests(unittest.TestCase):
    @settings(max_examples=30, deadline=None)
    @given(documents, st.sampled_from(['utf-8-sig', 'utf-16', 'utf-32']), st.sampled_from(['txt', 'csv', 'unknown']))
    def test_signed_unicode_documents(self, source, encoding, suffix):
        # A UTF-16 LE signature followed by NUL has the same bytes as a UTF-32 LE signature.
        assume(encoding != 'utf-16' or not source.startswith('\x00'))
        parsed = asyncio.run(FileParser().parse(source.encode(encoding), f'document.{suffix}'))
        self.assertEqual(parsed, source)


class ChunkTests(unittest.TestCase):
    @given(documents, st.integers(1, 40), st.integers(0, 48))
    @example("abc\n\ndef\n\nabc\n\n", 5, 4)
    @example("a\n\nb\n\ncccccccccccccc", 6, 3)
    @example("a\n\n\n\nb\n\n", 4, 3)
    @example("", 1, 0)
    def test_incremental_positions_reconstruct_the_full_split(self, source, size, overlap):
        original = chunk_text(source, size, overlap)
        previous = [[hashlib.sha256(text.encode()).hexdigest(), len(text)] for text in original]
        offset = len(source) // 2
        for edited in (source, source[:offset] + "X" + source[offset + 1:], source[offset:] + source[:offset]):
            changed, reused = changed_chunks(edited, size, overlap, previous)
            expected = chunk_text(edited, size, overlap)
            actual = dict(changed)
            seen = set()
            end = 0
            for old, new, count in reused:
                self.assertGreaterEqual(new, end)
                self.assertGreater(count, 0)
                for i in range(count):
                    self.assertNotIn(old + i, seen)
                    self.assertNotIn(new + i, actual)
                    seen.add(old + i)
                    actual[new + i] = original[old + i]
                end = new + count
            self.assertEqual(actual, dict(enumerate(expected)))
            if edited == source:
                self.assertEqual(changed, [])

    @given(documents, st.integers(1, 40), st.integers(0, 48))
    @example('a bb ccc', 4, 3)
    @example('a bbbbb c', 3, 2)
    @example(' \n\n\n\n  ', 2, 0)
    @example('', 1, 1)
    def test_ordered_cover(self, source, size, overlap):
        chunks = chunk_text(source, size, overlap)
        # Track every reachable end offset. Repeated text can admit several
        # alignments, and a greedy match could reject a valid cover.
        ends = {0}
        for chunk in chunks:
            self.assertTrue(0 < len(chunk) <= size)
            self.assertEqual(chunk.encode('utf-8').decode('utf-8'), chunk)
            ends = {
                start + len(chunk)
                for end in ends
                for start in range(max(0, end - overlap, end - len(chunk) + 1), end + 1)
                if source.startswith(chunk, start)
            }
            self.assertTrue(ends)
        self.assertIn(len(source), ends)

    def test_invalid_chunk_size(self):
        for size in (0, -1):
            with self.subTest(size=size), self.assertRaisesRegex(ValueError, 'chunk_size'):
                chunk_text('paragraph', size, 0)
