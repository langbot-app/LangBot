from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))


class CsvParserTests(unittest.IsolatedAsyncioTestCase):
    async def test_csv_sniffs_delimiter_and_preserves_quoted_values(self) -> None:
        from components.general_parsers.parsers.csv import parse_csv

        source = 'name;description;price\r\nTea;"loose leaf; green";4\r\nCoffee;"line one\nline two";5\r\n'
        text, metadata = await parse_csv(source.encode(), 'catalog.csv')

        self.assertIn('| name | description | price |', text)
        self.assertIn(r'| Tea | loose leaf; green | 4 |', text)
        self.assertIn('| Coffee | line one line two | 5 |', text)
        self.assertEqual(metadata['row_count'], 3)
        self.assertEqual(metadata['column_count'], 3)
        self.assertTrue(metadata['has_tables'])

    async def test_csv_escapes_markdown_pipes_and_pads_short_rows(self) -> None:
        from components.general_parsers.parsers.csv import parse_csv

        text, metadata = await parse_csv(b'name,value,extra\na,left | right\n', 'values.csv')

        self.assertIn(r'| a | left \| right |  |', text)
        self.assertEqual(metadata['column_count'], 3)

    async def test_empty_csv_returns_empty_result(self) -> None:
        from components.general_parsers.parsers.csv import parse_csv

        text, metadata = await parse_csv(b'\xef\xbb\xbf  \r\n', 'empty.csv')

        self.assertEqual(text, '')
        self.assertEqual(metadata['row_count'], 0)
        self.assertFalse(metadata['has_tables'])


class XlsxParserTests(unittest.IsolatedAsyncioTestCase):
    async def test_xlsx_extracts_multiple_sheets_and_metadata(self) -> None:
        from openpyxl import Workbook
        from components.general_parsers.parsers.xlsx import parse_xlsx

        workbook = Workbook()
        first = workbook.active
        first.title = 'Products'
        first.append(['Name', 'Price'])
        first.append(['Tea', 4])
        first.append(['Coffee', 5])
        second = workbook.create_sheet('Inventory')
        second.append(['SKU', 'Stock'])
        second.append(['A-1', 12])
        buffer = io.BytesIO()
        workbook.save(buffer)
        workbook.close()

        text, metadata = await parse_xlsx(buffer.getvalue(), 'store.xlsx')

        self.assertIn('## Products', text)
        self.assertIn('| Tea | 4 |', text)
        self.assertIn('## Inventory', text)
        self.assertIn('| A-1 | 12 |', text)
        self.assertEqual(metadata['sheet_count'], 2)
        self.assertEqual(metadata['sheet_names'], ['Products', 'Inventory'])
        self.assertEqual(metadata['row_count'], 5)
        self.assertTrue(metadata['has_tables'])

    async def test_xlsx_empty_workbook_has_no_table(self) -> None:
        from openpyxl import Workbook
        from components.general_parsers.parsers.xlsx import parse_xlsx

        workbook = Workbook()
        buffer = io.BytesIO()
        workbook.save(buffer)
        workbook.close()

        text, metadata = await parse_xlsx(buffer.getvalue(), 'empty.xlsx')

        self.assertEqual(text, '')
        self.assertFalse(metadata['has_tables'])
        self.assertEqual(metadata['sheet_count'], 1)


class SpreadsheetDispatchTests(unittest.TestCase):
    def test_mime_and_extension_dispatch_include_spreadsheets(self) -> None:
        from components.general_parsers.general_parsers import (
            MIME_EXTENSION_FALLBACK,
            PARSERS,
            _select_extension,
        )

        self.assertEqual(_select_extension('data.csv', 'text/csv')[0], 'csv')
        self.assertEqual(
            _select_extension('data.xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')[0],
            'xlsx',
        )
        self.assertEqual(_select_extension('data.csv', 'application/vnd.ms-excel')[0], 'csv')
        self.assertIn('csv', PARSERS)
        self.assertIn('xlsx', PARSERS)
        self.assertEqual(MIME_EXTENSION_FALLBACK['text/csv'], 'csv')


if __name__ == '__main__':
    unittest.main()
