import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const { decodeOriginalText, langRAGCanParse, uploadFormats } = loadTs(
  new URL(
    '../../src/app/home/knowledge/components/kb-docs/upload-formats.ts',
    import.meta.url,
  ),
);

const file = (name, bytes = 'text', type = '') =>
  new File([bytes], name, { type });

test('LangRAG reads its own formats and decodable text only', async () => {
  const zip = new Uint8Array([0x50, 0x4b, 3, 4, 0x14, 0, 6, 0]);
  const png = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  const gbk = new Uint8Array([0xd0, 0xd5, 0xc3, 0xfb, 0x2c, 0x31, 0x0d, 0x0a]);
  const utf16 = new Uint8Array([0xff, 0xfe, 0x61, 0, 0x2c, 0, 0x62, 0]);
  const cases = [
    ['guide.PDF', zip, true],
    ['guide.docx', zip, true],
    ['guide.zip', zip, true],
    ['guide.markdown', '# Hi', true],
    ['guide.htm', '<h1>Hi</h1>', true],
    ['diagram.png', png, true],
    ['photo.jpeg', png, true],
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

test('original previews decode the uploaded bytes independently of revision history', () => {
  const cases = [
    ['efbbbfe4b8ad', '中'],
    ['d0d5c3fb', '姓名'],
    ['fffe2d4e', '中'],
    ['feff4e2d', '中'],
    ['fffe00002d4e000080f60100', '中🚀'],
    ['0000feff00004e2d0001f680', '中🚀'],
    ['0000feff0000d800', undefined],
    ['fffe000000001100', undefined],
    ['fffe00002d4e', undefined],
    ['410042', undefined],
  ];
  for (const [hex, expected] of cases)
    assert.equal(decodeOriginalText(Buffer.from(hex, 'hex')), expected, hex);
});

test('uploadFormats returns built-in supported format hints', () => {
  assert.deepEqual(uploadFormats(), [
    'PDF',
    'DOCX',
    'TXT',
    'Markdown',
    'HTML',
    'PNG',
    'JPEG',
    'WebP',
    'GIF',
    'BMP',
    'TIFF',
    'ZIP',
  ]);
});
