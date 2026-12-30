import DocumentTitle from './DocumentTitle';
import {
  createContext,
  useLayoutEffect,
  useRef,
  type CSSProperties,
  type ReactNode,
  type MouseEvent,
} from 'react';
import { useTranslation } from 'react-i18next';
import { parseUTCTimestamp } from '@/app/home/monitoring/utils/dateUtils';
import './document.css';

export type ReadingPosition = {
  top: number;
  extent: number;
  mode: 'original' | 'source' | 'text';
};

export function restorePosition(
  viewport: HTMLElement,
  position: ReadingPosition | undefined,
  mode: ReadingPosition['mode'],
) {
  if (!position || !position.extent) return;
  // The same paragraph can occupy a different number of lines in source and preview.
  viewport.scrollTop =
    position.mode === mode
      ? position.top
      : (position.top / position.extent) *
        (viewport.scrollHeight - viewport.clientHeight);
}

export const HeadingDetails = createContext<ReactNode>(null);

// Older indices contain the passage but no PDF page. Locate a unique excerpt
// in rendered text, leaving the Markdown and the reader's selection untouched.
function revealPassage(viewport: HTMLElement, passage: string) {
  const body = viewport.querySelector('.markdown-body');
  if (!body) return;
  const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  const nodes: Text[] = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.textContent?.trim()) nodes.push(node as Text);
  }
  const lines = passage
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  const candidates = [
    passage.trim(),
    lines.at(-1),
    lines[0],
    ...lines.slice(1, 5),
  ];
  for (const text of new Set(candidates)) {
    if (!text) continue;
    const matches = nodes.filter((node) => node.data.includes(text));
    if (matches.length !== 1) continue;
    const node = matches[0];
    const index = node.data.indexOf(text);
    if (index !== node.data.lastIndexOf(text)) continue;
    const range = document.createRange();
    range.setStart(node, index);
    range.setEnd(node, index + text.length);
    viewport.scrollTop +=
      range.getBoundingClientRect().top -
      viewport.getBoundingClientRect().top -
      viewport.clientHeight / 3;
    if (typeof Highlight !== 'undefined' && CSS.highlights) {
      CSS.highlights.set('kb-passage', new Highlight(range));
      return () => {
        CSS.highlights.delete('kb-passage');
      };
    }
    return;
  }
}

function editedTime(date: Date, language: string) {
  const minutes = Math.max(
    0,
    Math.floor((Date.now() - date.getTime()) / 60000),
  );
  const relative = new Intl.RelativeTimeFormat(language, { numeric: 'auto' });
  if (!minutes) return '';
  if (minutes < 60) return relative.format(-minutes, 'minute');
  if (minutes < 1440) return relative.format(-Math.floor(minutes / 60), 'hour');
  return date.toLocaleDateString(language, { dateStyle: 'medium' });
}

export default function DocumentCanvas({
  title,
  onRename,
  editedAt,
  documentId,
  passage,
  positions,
  mode,
  onHistory,
  onClick,
  children,
}: {
  title?: string;
  onRename?: (name: string) => Promise<void>;
  editedAt?: string;
  documentId: string;
  passage?: string;
  positions: Map<string, ReadingPosition>;
  mode: ReadingPosition['mode'];
  onHistory?: (event: MouseEvent<HTMLButtonElement>) => void;
  onClick?: (event: MouseEvent<HTMLElement>) => void;
  children: ReactNode;
}) {
  const { t, i18n } = useTranslation();
  const viewport = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    restorePosition(viewport.current!, positions.get(documentId), mode);
    if (passage) return revealPassage(viewport.current!, passage);
  }, [documentId, mode, positions, passage]);
  const date = editedAt ? parseUTCTimestamp(editedAt) : null;
  const valid = date && !Number.isNaN(date.getTime());
  const time = valid ? editedTime(date, i18n.language) : '';
  const stamp = time
    ? t('knowledge.editor.updated', { time })
    : valid
      ? t('knowledge.editor.justEdited')
      : '';
  const fullTime = stamp ? date!.toLocaleString(i18n.language) : '';
  const details = stamp && (
    <div className="kb-details" title={fullTime}>
      {onHistory ? (
        <button
          type="button"
          onClick={onHistory}
          title={t('knowledge.editor.history') + ' · ' + fullTime}
          className="cursor-pointer rounded-sm hover:text-foreground hover:underline underline-offset-4"
        >
          {stamp}
        </button>
      ) : (
        stamp
      )}
    </div>
  );
  // Keep the editor's heading offset without inserting UI into contenteditable.
  const style = stamp
    ? ({ '--kb-edited': JSON.stringify(stamp) } as CSSProperties)
    : undefined;
  return (
    <article
      ref={viewport}
      data-kb-scroll
      className="kb-document min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-contain"
      style={style}
      onClick={onClick}
      onScroll={(event) => {
        const el = event.currentTarget;
        const extent = el.scrollHeight - el.clientHeight;
        if (extent > 0)
          positions.set(documentId, { top: el.scrollTop, extent, mode });
      }}
    >
      <div className="kb-canvas" data-editable={Boolean(onClick)}>
        {title && (
          <>
            <h1 className="kb-title">
              <DocumentTitle name={title} onRename={onRename} />
            </h1>
            {details}
          </>
        )}
        <HeadingDetails.Provider value={title ? null : details}>
          {children}
        </HeadingDetails.Provider>
      </div>
    </article>
  );
}
