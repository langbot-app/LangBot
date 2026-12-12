import type { CSSProperties, ReactNode, MouseEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { parseUTCTimestamp } from '@/app/home/monitoring/utils/dateUtils';
import './document.css';

export default function DocumentCanvas({
  title,
  editedAt,
  onClick,
  children,
}: {
  title?: string;
  editedAt?: string;
  onClick?: (event: MouseEvent<HTMLElement>) => void;
  children: ReactNode;
}) {
  const { t, i18n } = useTranslation();
  const date = editedAt ? parseUTCTimestamp(editedAt) : null;
  const stamp =
    date && !Number.isNaN(date.getTime())
      ? t('knowledge.editor.updated', {
          time: date.toLocaleString(i18n.language, {
            dateStyle: 'medium',
            timeStyle: 'short',
          }),
        })
      : '';
  // Share the same title spacing with the editable first heading without writing metadata into Markdown.
  const style = stamp
    ? ({ '--kb-edited': JSON.stringify(stamp) } as CSSProperties)
    : undefined;
  return (
    <article
      data-kb-scroll
      className="kb-document min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-contain"
      style={style}
      onClick={onClick}
    >
      <div className="kb-canvas" data-editable={Boolean(onClick)}>
        {title && (
          <h1 className="kb-title">{title.replace(/\.(md|markdown)$/i, '')}</h1>
        )}
        {children}
      </div>
    </article>
  );
}
