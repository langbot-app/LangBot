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
  const utf16 =
    bytes[0] === 0xff && bytes[1] === 0xfe
      ? 'utf-16le'
      : bytes[0] === 0xfe && bytes[1] === 0xff
        ? 'utf-16be'
        : null;
  if (utf16) {
    try {
      const text = new TextDecoder(utf16, { fatal: true }).decode(bytes);
      return !text.includes('\0');
    } catch {
      return false;
    }
  }
  // Tab, LF, VT, FF and CR occur in text; ESC is used by ISO-2022-JP.
  return bytes.every(
    (byte) => byte >= 0x20 || (byte >= 0x09 && byte <= 0x0d) || byte === 0x1b,
  );
}
