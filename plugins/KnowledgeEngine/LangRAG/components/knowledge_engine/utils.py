from __future__ import annotations

import asyncio
import codecs
import re
from typing import Any, Callable

import chardet

_TABLE_NEWLINE_RE = re.compile(r'[\r\n]+')
_LATIN_WORD_RE = re.compile(r'[A-Za-z0-9_]+')
_CJK_CHAR_RE = re.compile(r'[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af]')
_PAGE_MARKER_RE = re.compile(r'<!-- PAGE:\d+ -->\n?')


def decode_text(file_bytes: bytes, *, detect_encoding: Callable[[bytes], dict[str, Any]] | None = None) -> str:
    """Prefer Unicode signatures and valid UTF-8 over encoding guesses, with CJK fallbacks."""
    if not file_bytes:
        return ''
    # UTF-32 LE shares its first two BOM bytes with UTF-16 LE.
    if file_bytes.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return file_bytes.decode('utf-32', errors='ignore')
    if file_bytes.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return file_bytes.decode('utf-16', errors='ignore')

    # Unmarked UTF-16/32 ASCII text can also be valid UTF-8 containing NULs.
    if file_bytes.startswith(codecs.BOM_UTF8) or b'\x00' not in file_bytes:
        try:
            return file_bytes.decode('utf-8-sig')
        except UnicodeDecodeError:
            pass

    detector = detect_encoding or chardet.detect
    detected = detector(file_bytes) or {}
    detected_encoding = detected.get('encoding')
    confidence = detected.get('confidence') or 0
    if detected_encoding and confidence >= 0.6:
        return file_bytes.decode(detected_encoding, errors='ignore')

    for encoding in ('gb18030', 'gbk', 'big5'):
        try:
            return file_bytes.decode(encoding)
        except UnicodeDecodeError:
            pass

    return file_bytes.decode(detected_encoding or 'utf-8', errors='ignore')


def escape_markdown_table_cell(value: Any) -> str:
    """Normalize line breaks and escape literal pipes in a Markdown table cell."""
    if value is None:
        return ''
    text = _TABLE_NEWLINE_RE.sub(' ', str(value))
    return text.replace('|', r'\|').strip()


def count_words(text: str) -> int:
    """Count Latin words and CJK characters as searchable text units."""
    if not text:
        return 0
    return len(_LATIN_WORD_RE.findall(text)) + len(_CJK_CHAR_RE.findall(text))


def strip_page_markers(text: str) -> str:
    """Remove the ``<!-- PAGE:N -->`` markers the PDF parser emits."""
    return _PAGE_MARKER_RE.sub('', text)


def config_bool(value: Any) -> bool:
    """Parse bool-like config values from UI/plugin configs."""
    if isinstance(value, str):
        return value.strip().lower() in {'1', 'true', 'yes', 'y', 'on'}
    return bool(value)


def find_page(position: int, page_positions: list[tuple[int, int]]) -> int | None:
    """Find which page a text position belongs to.

    page_positions is a sorted list of (char_position, page_number).
    Returns the page number for the largest marker position <= the given position.
    """
    result = None
    for pos, page in page_positions:
        if pos <= position:
            result = page
        else:
            break
    return result


async def run_sync(sync_func: Callable, *args: Any, **kwargs: Any) -> Any:
    """Run a synchronous function in a thread to avoid blocking the event loop."""
    return await asyncio.to_thread(sync_func, *args, **kwargs)
