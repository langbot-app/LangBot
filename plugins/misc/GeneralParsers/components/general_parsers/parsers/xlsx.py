from __future__ import annotations

import io
import logging

from ..utils import count_words, escape_markdown_table_cell, run_sync

logger = logging.getLogger(__name__)


async def parse_xlsx(file_bytes: bytes, filename: str) -> tuple[str, dict]:
    """Extract worksheets from an XLSX workbook as Markdown tables.

    Cached formula results are read when present (data_only=True). Formula cells
    without cached results are returned as empty values by openpyxl.
    """
    logger.info('Parsing XLSX file: %s', filename)

    def _sync() -> tuple[str, dict]:
        from openpyxl import load_workbook

        workbook = load_workbook(
            io.BytesIO(file_bytes),
            read_only=True,
            data_only=True,
        )
        parts: list[str] = []
        total_rows = 0
        total_tables = 0
        sheet_names: list[str] = []
        try:
            for worksheet in workbook.worksheets:
                sheet_names.append(worksheet.title)
                rows = [
                    [escape_markdown_table_cell(value) for value in row]
                    for row in worksheet.iter_rows(values_only=True)
                ]
                while rows and not any(cell for cell in rows[-1]):
                    rows.pop()
                if not rows:
                    continue

                width = max(len(row) for row in rows)
                normalized = [
                    row + [''] * (width - len(row))
                    for row in rows
                ]
                parts.append(f'## {worksheet.title}')
                parts.append('| ' + ' | '.join(normalized[0]) + ' |')
                parts.append('| ' + ' | '.join(['---'] * width) + ' |')
                parts.extend('| ' + ' | '.join(row) + ' |' for row in normalized[1:])
                total_rows += len(rows)
                total_tables += 1
        finally:
            workbook.close()

        text = '\n\n'.join(parts)
        return text, {
            'word_count': count_words(text),
            'sheet_count': len(sheet_names),
            'sheet_names': sheet_names,
            'row_count': total_rows,
            'has_tables': total_tables > 0,
        }

    return await run_sync(_sync)
