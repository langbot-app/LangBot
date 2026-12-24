import mime from 'mime';

const BUILT_IN_FORMATS = [
  { label: 'PDF', extensions: ['.pdf'] },
  { label: 'DOCX', extensions: ['.docx'] },
  { label: 'TXT', extensions: ['.txt'] },
  { label: 'Markdown', extensions: ['.md', '.markdown'] },
  { label: 'HTML', extensions: ['.html'] },
  { label: 'ZIP', extensions: ['.zip'] },
];

const builtInExtensions = BUILT_IN_FORMATS.flatMap((f) => f.extensions);

function extensionOf(name: string) {
  return name.toLowerCase().match(/\.[^.]+$/)?.[0] ?? '';
}

/** Core passes parsers a type guessed from the name, so match by name first. */
export function documentType(file: File) {
  const reported = file.type === 'application/octet-stream' ? '' : file.type;
  return mime.getType(extensionOf(file.name)) ?? reported;
}

/** Formats that only installed parsers can read, plus everything to accept. */
export function uploadFormats(parserTypes: string[]) {
  const labels = new Set(BUILT_IN_FORMATS.map((f) => f.label));
  // DOC stays selectable so the dialog can explain how to convert it.
  const accept = new Set([...builtInExtensions, '.doc', '.csv']);
  for (const type of parserTypes) {
    const extensions = [...(mime.getAllExtensions(type) ?? [])].map(
      (extension) => `.${extension}`,
    );
    accept.add(type);
    extensions.forEach((extension) => accept.add(extension));
    if (!extensions.some((e) => builtInExtensions.includes(e))) {
      const primary = mime.getExtension(type);
      if (primary) labels.add(primary.toUpperCase());
    }
  }
  return { labels: [...labels], accept: [...accept].join(',') };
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
