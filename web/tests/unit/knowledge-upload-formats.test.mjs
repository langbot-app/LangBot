import assert from 'node:assert/strict';
import test from 'node:test';
import mime from 'mime';
import { loadTs } from './load-ts.mjs';

const { documentType, langRAGCanParse, uploadFormats } = loadTs(
  new URL(
    '../../src/app/home/knowledge/components/kb-docs/upload-formats.ts',
    import.meta.url,
  ),
  { mime: { __esModule: true, default: mime } },
);

const XLSX =
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
const file = (name, bytes = 'text', type = '') =>
  new File([bytes], name, { type });

test('the document type comes from the name before the browser', () => {
  assert.equal(documentType(file('a.xlsx')), XLSX);
  assert.equal(documentType(file('A.XLSX', 'x', 'application/zip')), XLSX);
  // Windows reports CSV as Excel when Office is installed.
  assert.equal(
    documentType(file('a.csv', 'x', 'application/vnd.ms-excel')),
    'text/csv',
  );
  assert.equal(
    documentType(file('a.unknownext', 'x', 'image/png')),
    'image/png',
  );
  assert.equal(
    documentType(file('a.unknownext', 'x', 'application/octet-stream')),
    '',
  );
  assert.equal(documentType(file('README')), '');
});

test('LangRAG reads its own formats and decodable text only', async () => {
  const zip = new Uint8Array([0x50, 0x4b, 3, 4, 0x14, 0, 6, 0]);
  const gbk = new Uint8Array([0xd0, 0xd5, 0xc3, 0xfb, 0x2c, 0x31, 0x0d, 0x0a]);
  const utf16 = new Uint8Array([0xff, 0xfe, 0x61, 0, 0x2c, 0, 0x62, 0]);
  const cases = [
    ['guide.PDF', zip, true],
    ['guide.docx', zip, true],
    ['guide.zip', zip, true],
    ['guide.markdown', '# Hi', true],
    ['book.xlsx', zip, false],
    ['renamed.csv', zip, false],
    ['README', zip, false],
    ['old.doc', 'plain text', false],
    ['table.csv', 'name,1\r\n', true],
    ['gbk.csv', gbk, true],
    ['utf16.csv', utf16, true],
    ['broken-utf16.bin', new Uint8Array([0xff, 0xfe, 0x00, 0xd8]), false],
    ['README', 'plain text', true],
  ];
  for (const [name, bytes, expected] of cases)
    assert.equal(await langRAGCanParse(file(name, bytes)), expected, name);
});

test('installed parsers extend the picker without repeating built-in formats', () => {
  const plain = uploadFormats([]);
  assert.deepEqual(plain.labels, [
    'PDF',
    'DOCX',
    'TXT',
    'Markdown',
    'HTML',
    'ZIP',
  ]);
  assert.ok(!plain.accept.includes('.xlsx'));

  const extended = uploadFormats([
    'application/pdf',
    'text/plain',
    XLSX,
    'application/x-not-registered',
  ]);
  assert.deepEqual(extended.labels, [...plain.labels, 'XLSX']);
  const accept = extended.accept.split(',');
  for (const entry of ['.xlsx', XLSX, 'application/x-not-registered'])
    assert.ok(accept.includes(entry), entry);
});
