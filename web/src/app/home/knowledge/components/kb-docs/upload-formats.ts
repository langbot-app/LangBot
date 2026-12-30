const BUILT_IN_FORMATS = [
  { label: 'PDF', extensions: ['.pdf'] },
  { label: 'DOCX', extensions: ['.docx'] },
  { label: 'TXT', extensions: ['.txt'] },
  { label: 'Markdown', extensions: ['.md', '.markdown'] },
  { label: 'HTML', extensions: ['.html', '.htm'] },
  { label: 'PNG', extensions: ['.png'] },
  { label: 'JPEG', extensions: ['.jpg', '.jpeg'] },
  { label: 'WebP', extensions: ['.webp'] },
  { label: 'GIF', extensions: ['.gif'] },
  { label: 'BMP', extensions: ['.bmp'] },
  { label: 'TIFF', extensions: ['.tif', '.tiff'] },
  { label: 'ZIP', extensions: ['.zip'] },
];

const builtInExtensions = BUILT_IN_FORMATS.flatMap((f) => f.extensions);

function extensionOf(name: string) {
  return name.toLowerCase().match(/\.[^.]+$/)?.[0] ?? '';
}

function unicodeBom(bytes: Uint8Array) {
  // UTF-32 LE shares its first two bytes with UTF-16 LE.
  if (bytes[0] === 0xff && bytes[1] === 0xfe)
    return bytes[2] === 0 && bytes[3] === 0 ? 'utf-32le' : 'utf-16le';
  if (
    bytes[0] === 0 &&
    bytes[1] === 0 &&
    bytes[2] === 0xfe &&
    bytes[3] === 0xff
  )
    return 'utf-32be';
  if (bytes[0] === 0xfe && bytes[1] === 0xff) return 'utf-16be';
}

// TextDecoder does not support UTF-32. Only decode complete Unicode scalars.
function decodeUtf32(bytes: Uint8Array, littleEndian: boolean) {
  if (bytes.byteLength % 4) return;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let text = '';
  for (let offset = 4; offset < bytes.byteLength; offset += 4) {
    const point = view.getUint32(offset, littleEndian);
    if (!point || point > 0x10ffff || (point >= 0xd800 && point <= 0xdfff))
      return;
    text += String.fromCodePoint(point);
  }
  return text;
}

// Original previews outlive the first Markdown revision. Follow LangRAG's BOM
// precedence, then try strict UTF-8 and the supported legacy CJK fallbacks.
export function decodeOriginalText(bytes: Uint8Array): string | undefined {
  const bom = unicodeBom(bytes);
  if (bom === 'utf-32le' || bom === 'utf-32be')
    return decodeUtf32(bytes, bom === 'utf-32le');
  for (const encoding of bom ? [bom] : ['utf-8', 'gb18030', 'big5']) {
    try {
      const text = new TextDecoder(encoding, { fatal: true }).decode(bytes);
      return text.includes('\0') ? undefined : text;
    } catch {
      // Only unmarked text can fall back to another encoding.
    }
  }
}

/** Format hints for the drop zone. */
export function uploadFormats() {
  return BUILT_IN_FORMATS.map((f) => f.label);
}

/**
 * LangRAG decodes any format it does not know as text, so binary files would
 * be indexed as garbage. Legacy encodings such as GBK have to keep working,
 * which rules out requiring valid UTF-8; control bytes identify binary data.
 */
export async function langRAGCanParse(file: File) {
  const extension = extensionOf(file.name);
  if (extension === '.doc') return false;
  if (builtInExtensions.includes(extension)) return true;

  const bytes = new Uint8Array(await file.arrayBuffer());
  if (unicodeBom(bytes)) return decodeOriginalText(bytes) !== undefined;
  // Tab, LF, VT, FF and CR occur in text; ESC is used by ISO-2022-JP.
  return bytes.every(
    (byte) => byte >= 0x20 || (byte >= 0x09 && byte <= 0x0d) || byte === 0x1b,
  );
}
