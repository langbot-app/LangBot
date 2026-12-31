"""Built-in document parser for LangRAG.

Extracts structured text, sections, tables, and optional Vision OCR / image
descriptions from PDF (via isolated PyMuPDF worker), DOCX, Markdown, HTML,
plain text, and image files.
"""

from __future__ import annotations

from bisect import bisect_right
import codecs
from importlib import import_module
import io
import logging
import re
from typing import Any, Callable, Optional, Union
import zipfile

import chardet
from components.offload import BoundedOffload
from langbot_plugin.api.entities.builtin.rag.models import ParseResult, TextSection

from .illustrations import illustrated_pages
from .utils import decode_text, escape_markdown_table_cell, find_page
from .vision import InvokeVision

logger = logging.getLogger(__name__)

MAX_PARSER_FILE_BYTES = 16 * 1024 * 1024

PARSERS = {
    'pdf': '.parsers.pdf:parse_pdf',
    'docx': '.parsers.docx:parse_docx',
    'doc': None,  # not supported
    'txt': '.parsers.html_text:parse_txt',
    'md': '.parsers.html_text:parse_md',
    'markdown': '.parsers.html_text:parse_md',
    'html': '.parsers.html_text:parse_html',
    'htm': '.parsers.html_text:parse_html',
    'png': '.parsers.image:parse_image',
    'jpg': '.parsers.image:parse_image',
    'jpeg': '.parsers.image:parse_image',
    'webp': '.parsers.image:parse_image',
    'gif': '.parsers.image:parse_image',
    'bmp': '.parsers.image:parse_image',
    'tif': '.parsers.image:parse_image',
    'tiff': '.parsers.image:parse_image',
}

# UTF-32 LE starts with the UTF-16 LE signature.
_UNICODE_SIGNATURES = (codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE, codecs.BOM_UTF32_BE)

VISION_AWARE_EXTENSIONS = {
    'pdf',
    'docx',
    'md',
    'markdown',
    'html',
    'htm',
    'png',
    'jpg',
    'jpeg',
    'webp',
    'gif',
    'bmp',
    'tif',
    'tiff',
}

TEXT_DECODER_EXTENSIONS = {'txt', 'md', 'markdown', 'html', 'htm'}

MIME_EXTENSION_FALLBACK = {
    'application/pdf': 'pdf',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'docx',
    'text/plain': 'txt',
    'text/markdown': 'md',
    'text/html': 'html',
    'image/png': 'png',
    'image/jpeg': 'jpg',
    'image/webp': 'webp',
    'image/gif': 'gif',
    'image/bmp': 'bmp',
    'image/tiff': 'tiff',
}


def _filename_extension(filename: str) -> str:
    if '.' not in filename:
        return ''
    return filename.rsplit('.', 1)[-1].lower()


_EXTENSION_CANONICAL = {
    'markdown': 'md',
    'htm': 'html',
    'jpeg': 'jpg',
    'tif': 'tiff',
}


def _select_extension(filename: str, mime_type: str) -> tuple[str, str, str | None]:
    filename_extension = _filename_extension(filename)
    normalized_mime = (mime_type or '').split(';', 1)[0].strip().lower()
    mime_extension = MIME_EXTENSION_FALLBACK.get(normalized_mime, '')
    if filename_extension in PARSERS:
        canonical = _EXTENSION_CANONICAL.get(filename_extension, filename_extension)
        warning = None
        if mime_extension and mime_extension != canonical:
            warning = (
                f"MIME type {normalized_mime} disagrees with .{filename_extension}; "
                f"used filename extension"
            )
        return filename_extension, 'filename', warning
    if mime_extension:
        warning = (
            f"Unsupported extension .{filename_extension}; fell back to MIME type {normalized_mime}"
            if filename_extension
            else None
        )
        return mime_extension, 'mime_type', warning
    if filename_extension:
        return filename_extension, 'filename', None
    return '', 'unknown', None


def _content_extension(file_bytes: bytes) -> str:
    """Recognize documents whose file name lost its extension."""
    if file_bytes.startswith(b'%PDF-'):
        return 'pdf'
    if file_bytes.startswith(b'PK\x03\x04'):
        try:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as archive:
                archive.getinfo('word/document.xml')
        except (zipfile.BadZipFile, KeyError):
            return ''
        return 'docx'
    return ''


_FENCE_OPEN_RE = re.compile(r'^[ ]{0,3}(`{3,}|~{3,})(.*)$')
_TOP_LEVEL_NUMBERED_LINE_RE = re.compile(r'^(\d+)\.\s+(.+)$')
_NUMBERED_HEADING_MAX_LEN = 60
_NUMBERED_HEADING_END_PUNCT = frozenset('.。;；,，!！')


def _find_fenced_code_ranges(text: str) -> list[tuple[int, int]]:
    """Return half-open character ranges for Markdown fenced code blocks."""
    ranges: list[tuple[int, int]] = []
    pos = 0
    fence_char = ''
    fence_len = 0
    fence_start: int | None = None

    for line in text.splitlines(keepends=True):
        line_start = pos
        line_end = pos + len(line)
        stripped = line.rstrip('\r\n')

        if fence_start is None:
            match = _FENCE_OPEN_RE.match(stripped)
            if match:
                fence_str, info = match.group(1), match.group(2)
                if not (fence_str[0] == '`' and '`' in info):
                    fence_char = fence_str[0]
                    fence_len = len(fence_str)
                    fence_start = line_start
        else:
            close_candidate = stripped.lstrip(' ')
            leading_spaces = len(stripped) - len(close_candidate)
            trimmed = close_candidate.rstrip(' \t')
            if (
                leading_spaces <= 3
                and len(trimmed) >= fence_len
                and set(trimmed) == {fence_char}
            ):
                ranges.append((fence_start, line_end))
                fence_start = None

        pos = line_end

    if fence_start is not None:
        ranges.append((fence_start, len(text)))

    return ranges


def _in_ranges(pos: int, ranges: list[tuple[int, int]]) -> bool:
    for start, end in ranges:
        if pos < start:
            return False
        if start <= pos < end:
            return True
    return False


def _is_numbered_section_heading(
    stripped_lines: list[str],
    line_idx: int,
    match: re.Match[str],
) -> bool:
    """Filter out ordinary ordered lists so only genuine numbered sections split."""
    number = int(match.group(1))
    if number < 1 or number > 99:
        return False

    title = match.group(2).strip()
    if not title or len(title) > _NUMBERED_HEADING_MAX_LEN or title[-1] in _NUMBERED_HEADING_END_PUNCT:
        return False

    prev_line = None
    for idx in range(line_idx - 1, -1, -1):
        if stripped_lines[idx]:
            prev_line = stripped_lines[idx]
            break

    next_line = None
    for idx in range(line_idx + 1, len(stripped_lines)):
        if stripped_lines[idx]:
            next_line = stripped_lines[idx]
            break

    if next_line is None or _TOP_LEVEL_NUMBERED_LINE_RE.match(next_line):
        return False
    if prev_line is not None and (
        _TOP_LEVEL_NUMBERED_LINE_RE.match(prev_line) or prev_line.endswith((':', '：'))
    ):
        return False
    return True


def _load_parser(parser_ref: str):
    module_name, attr_name = parser_ref.split(':', 1)
    module = import_module(module_name, package=__package__)
    return getattr(module, attr_name)


def split_sections(text: str, filename: str, track_pages: bool = False) -> list[TextSection]:
    """Split text into sections based on heading patterns.

    Supports Markdown headings, Chinese chapter/section numbering,
    numeric outlines (1. / 1.1 / 1.1.1), and English chapter/section labels.
    """
    if not text:
        return []

    page_marker_re = re.compile(r'<!-- PAGE:(\d+) -->\n?')
    page_positions: list[tuple[int, int]] = []
    if track_pages:
        offset = 0
        for m in page_marker_re.finditer(text):
            clean_pos = m.start() - offset
            page_positions.append((clean_pos, int(m.group(1))))
            offset += len(m.group(0))
        text = page_marker_re.sub('', text)

    fenced_ranges = _find_fenced_code_ranges(text)
    line_starts: list[int] = []
    stripped_lines: list[str] = []
    line_offset = 0
    for raw_line in text.splitlines(keepends=True):
        line_starts.append(line_offset)
        stripped_lines.append(raw_line.strip())
        line_offset += len(raw_line)

    top_level_numbered_pattern = re.compile(r'^(\d+)\.[^\S\r\n]+(\S.*)$', re.MULTILINE)

    heading_patterns = [
        (
            re.compile(r'^(#{1,6})[^\S\r\n]+(\S.*)$', re.MULTILINE),
            lambda m: len(m.group(1)),
            lambda m: m.group(2).strip(),
        ),
        (
            re.compile(r'^第[一二三四五六七八九十百千\d]+[章篇部][^\S\r\n]*(\S.*)$', re.MULTILINE),
            lambda m: 1,
            lambda m: m.group(0).strip(),
        ),
        (
            re.compile(r'^第[一二三四五六七八九十百千\d]+[节][^\S\r\n]*(\S.*)$', re.MULTILINE),
            lambda m: 2,
            lambda m: m.group(0).strip(),
        ),
        (
            re.compile(r'^(\d+\.\d+\.\d+)[^\S\r\n]+(\S.*)$', re.MULTILINE),
            lambda m: 3,
            lambda m: m.group(0).strip(),
        ),
        (
            re.compile(r'^(\d+\.\d+)[^\S\r\n]+(\S.*)$', re.MULTILINE),
            lambda m: 2,
            lambda m: m.group(0).strip(),
        ),
        (
            top_level_numbered_pattern,
            lambda m: 1,
            lambda m: m.group(0).strip(),
        ),
        (
            re.compile(r'^(?:Chapter|CHAPTER)[^\S\r\n]+\w+[^\S\r\n]*[.:：][^\S\r\n]*(\S.*)$', re.MULTILINE),
            lambda m: 1,
            lambda m: m.group(0).strip(),
        ),
        (
            re.compile(r'^(?:Section|SECTION)[^\S\r\n]+\w+[^\S\r\n]*[.:：][^\S\r\n]*(\S.*)$', re.MULTILINE),
            lambda m: 2,
            lambda m: m.group(0).strip(),
        ),
        (
            re.compile(r'^(?:Article|ARTICLE)[^\S\r\n]+\w+[^\S\r\n]*[.:：][^\S\r\n]*(\S.*)$', re.MULTILINE),
            lambda m: 2,
            lambda m: m.group(0).strip(),
        ),
    ]

    all_matches = []
    for pattern, level_func, heading_func in heading_patterns:
        is_numbered_pattern = pattern is top_level_numbered_pattern
        for m in pattern.finditer(text):
            if fenced_ranges and _in_ranges(m.start(), fenced_ranges):
                continue
            if is_numbered_pattern:
                line_idx = bisect_right(line_starts, m.start()) - 1
                if line_idx < 0 or not _is_numbered_section_heading(stripped_lines, line_idx, m):
                    continue
            all_matches.append((m.start(), m.end(), level_func(m), heading_func(m)))

    if not all_matches:
        if page_positions:
            return [
                TextSection(
                    content=text,
                    heading=filename,
                    level=0,
                    page=page_positions[0][1],
                )
            ]
        return []

    all_matches.sort(key=lambda x: (x[0], -x[1]))

    deduped = []
    last_end = -1
    for start, end, level, heading in all_matches:
        if start >= last_end:
            deduped.append((start, end, level, heading))
            last_end = end

    sections = []
    for i, (start, end, level, heading) in enumerate(deduped):
        content_start = end
        content_end = deduped[i + 1][0] if i + 1 < len(deduped) else len(text)
        body = text[content_start:content_end].strip()
        content = f'{heading}\n{body}' if body else heading
        if content:
            page = find_page(start, page_positions) if page_positions else None
            sections.append(
                TextSection(
                    content=content,
                    heading=heading,
                    level=level,
                    page=page,
                )
            )

    preamble = text[: deduped[0][0]].strip()
    if preamble:
        page = find_page(0, page_positions) if page_positions else None
        sections.insert(
            0,
            TextSection(
                content=preamble,
                heading=filename,
                level=0,
                page=page,
            ),
        )

    return sections


class FileParser:
    """Built-in document parser for LangRAG supporting PDF, DOCX, Markdown, HTML, TXT, and images."""

    def __init__(self, offload=None):
        self.offload = offload or BoundedOffload()

    async def _run_sync(self, sync_func: Callable, *args: Any, **kwargs: Any) -> Any:
        try:
            return await self.offload.run(sync_func, *args, **kwargs)
        except Exception as e:
            logger.error(f'Error running synchronous function {sync_func.__name__}: {e}')
            raise

    def _decode_text(self, file_bytes: bytes) -> str:
        return decode_text(file_bytes, detect_encoding=chardet.detect)

    async def parse_document(
        self,
        file_bytes: bytes,
        filename: str,
        *,
        mime_type: str = '',
        invoke_vision: Optional[InvokeVision] = None,
        prepared_markdown: str | None = None,
        docx_image_refs: dict[str, str] | None = None,
    ) -> ParseResult:
        """Parse a binary document into structured text, sections, and metadata."""
        if len(file_bytes) > MAX_PARSER_FILE_BYTES:
            raise ValueError('File exceeds the 16 MiB internal parser limit')

        extension, extension_source, extension_warning = _select_extension(filename, mime_type)
        if extension not in PARSERS:
            detected = await self._run_sync(_content_extension, file_bytes)
            if detected:
                extension, extension_source = detected, 'content'

        extra_metadata: dict[str, Any] = {}
        if extension in PARSERS:
            parser_ref = PARSERS[extension]
            if parser_ref is None:
                logger.warning(f'Direct .{extension} parsing is not supported for {filename}. Please convert to .docx first.')
                raise NotImplementedError('Direct .doc parsing not supported. Please convert to .docx first.')

            parser_func = _load_parser(parser_ref)
            kwargs: dict[str, Any] = {}
            if extension in VISION_AWARE_EXTENSIONS:
                kwargs['invoke_vision'] = invoke_vision
            if extension == 'docx':
                kwargs['image_refs'] = docx_image_refs
            if extension in {'md', 'markdown'}:
                kwargs['prepared_markdown'] = prepared_markdown
            if extension in TEXT_DECODER_EXTENSIONS or extension == 'docx':
                kwargs['offload'] = self.offload
            if extension in TEXT_DECODER_EXTENSIONS:
                kwargs['decode_fn'] = self._decode_text

            result = await parser_func(file_bytes, filename, **kwargs)
            if isinstance(result, tuple):
                text, extra_metadata = result
            else:
                text = result
        else:
            logger.warning(f'Unsupported file format: {extension} for file {filename}, trying as text')
            text = await self._run_sync(self._decode_text, file_bytes)
            # NUL characters in an unsigned file mean binary data. Indexing it would store
            # unreadable passages, and PostgreSQL rejects the character.
            if '\x00' in text and not file_bytes.startswith(_UNICODE_SIGNATURES):
                raise ValueError(
                    f'{filename} is not a text file and its format was not recognized. '
                    'Upload it with its file extension, such as .docx or .pdf.'
                )

        if text is None:
            text = ''

        if extension == 'pdf' and prepared_markdown is not None:
            text, sections = await self._run_sync(
                illustrated_pages, text, extra_metadata['page_count'], prepared_markdown,
            )
        else:
            sections = await self._run_sync(split_sections, text, filename, track_pages=(extension == 'pdf'))
            if extension == 'pdf':
                text = re.sub(r'<!-- PAGE:\d+ -->\n?', '', text)

        metadata: dict[str, Any] = {
            'filename': filename,
            'mime_type': mime_type,
            'extension': extension,
            'extension_source': extension_source,
        }
        if extension_warning:
            metadata['extension_warning'] = extension_warning
        metadata.update(extra_metadata)

        return ParseResult(text=text, sections=sections, metadata=metadata)

    async def parse(self, file_bytes: bytes, filename: str, mime_type: str = '') -> Union[str, None]:
        """Extract plain/Markdown text from file bytes, returning None on parse failure."""
        if len(file_bytes) > MAX_PARSER_FILE_BYTES:
            raise ValueError('File exceeds the 16 MiB internal parser limit')
        try:
            result = await self.parse_document(file_bytes, filename, mime_type=mime_type)
            return result.text
        except Exception as e:
            logger.error(f'Failed to parse file {filename}: {e}')
            return None

    async def markdown_index_text(self, md_content: str) -> str:
        """Render Markdown to clean structured text for chunking and search."""
        def _parse_markdown_sync():
            import markdown
            from bs4 import BeautifulSoup

            html_content = markdown.markdown(
                md_content, extensions=['extra', 'codehilite', 'tables', 'toc', 'fenced_code']
            )
            soup = BeautifulSoup(html_content, 'html.parser')
            text_parts = []
            for element in soup.children:
                if element.name in ['h1', 'h2', 'h3', 'h4', 'h5', 'h6']:
                    level = int(element.name[1])
                    text_parts.append('#' * level + ' ' + element.get_text().strip())
                elif element.name == 'p':
                    text = element.get_text().strip()
                    if text:
                        text_parts.append(text)
                elif element.name in ['ul', 'ol']:
                    for li in element.find_all('li'):
                        text_parts.append(f'* {li.get_text().strip()}')
                elif element.name == 'pre':
                    code_block = element.get_text().strip()
                    if code_block:
                        text_parts.append(f'```\n{code_block}\n```')
                elif element.name == 'table':
                    table_str = self._extract_table_to_markdown_sync(element)
                    if table_str:
                        text_parts.append(table_str)
                elif element.name:
                    text = element.get_text(separator=' ', strip=True)
                    if text:
                        text_parts.append(text)
            cleaned_text = re.sub(r'\n\s*\n', '\n\n', '\n'.join(text_parts))
            return cleaned_text.strip()

        return await self._run_sync(_parse_markdown_sync)

    def _extract_table_to_markdown_sync(self, table_element) -> str:
        rows = []
        for tr in table_element.find_all('tr'):
            # A row can mix th and td cells, so read both in document order.
            cells = [escape_markdown_table_cell(cell.get_text().strip()) for cell in tr.find_all(['th', 'td'])]
            if cells:
                rows.append(cells)

        if not rows:
            return ''

        if table_element.find('th') is None:
            return '\n'.join(' | '.join(row) for row in rows)

        # A leading spanning header can be narrower than later rows.
        col_count = max(len(row) for row in rows)
        table_lines = [' | '.join(row + [''] * (col_count - len(row))) for row in rows]
        table_lines.insert(1, ' | '.join(['---'] * col_count))
        return '\n'.join(table_lines)
