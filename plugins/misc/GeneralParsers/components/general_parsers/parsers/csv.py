from __future__ import annotations

import csv
import io
import logging

from ..utils import count_words, decode_text, escape_markdown_table_cell

logger = logging.getLogger(__name__)


async def parse_csv(file_bytes: bytes, filename: str) -> tuple[str, dict]:
    """Parse a CSV document into a Markdown table for downstream retrieval.

    The standard-library CSV reader handles quoted delimiters and embedded
    newlines. Rows are normalized to the header width so malformed short or
    long records do not produce invalid Markdown tables.
    """
    logger.info('Parsing CSV file: %s', filename)
    content = decode_text(file_bytes)
    if not content.strip():
        return '', {'word_count': 0, 'row_count': 0, 'column_count': 0, 'has_tables': False}

    sample = content[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=',;\t|')
    except csv.Error:
        dialect = csv.excel

    rows = list(csv.reader(io.StringIO(content, newline=''), dialect))
    rows = [row for row in rows if any(cell.strip() for cell in row)]
    if not rows:
        return '', {'word_count': 0, 'row_count': 0, 'column_count': 0, 'has_tables': False}

    width = max(len(row) for row in rows)
    normalized = [
        [escape_markdown_table_cell(cell) for cell in row[:width]]
        + [''] * max(0, width - len(row))
        for row in rows
    ]
    header = normalized[0]
    lines = [
        '| ' + ' | '.join(header) + ' |',
        '| ' + ' | '.join(['---'] * width) + ' |',
    ]
    lines.extend('| ' + ' | '.join(row) + ' |' for row in normalized[1:])
    text = '\n'.join(lines)
    return text, {
        'word_count': count_words(text),
        'row_count': len(rows),
        'column_count': width,
        'has_tables': True,
    }
