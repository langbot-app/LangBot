import { useEffect, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { useEditor } from './EditorContext';

const SLIDE_MS = 200;

/**
 * A pane beside the canvas, or below it on phones. Its content stays mounted
 * once it has been opened.
 */
export default function SidePane({
  open,
  width,
  onResize,
  label,
  children,
}: {
  open: boolean;
  width: number;
  /** Lets the pane be dragged wider; called with the width asked for. */
  onResize?: (width: number) => void;
  label: string;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const { compact: below, short } = useEditor();
  const [dragging, setDragging] = useState(false);
  const [opened, setOpened] = useState(open);
  useEffect(() => {
    if (open) setOpened(true);
  }, [open]);
  return (
    <div
      inert={!open}
      role="region"
      aria-label={label}
      aria-hidden={!open}
      className="w-full shrink-0 relative overflow-hidden transition-[width,height] ease-out motion-reduce:transition-none @3xl/editor:h-full"
      style={{
        ...(below
          ? { height: open ? (short ? '100%' : '58%') : 0 }
          : { width: open ? `min(100%, ${width}px)` : 0 }),
        transitionDuration: dragging ? '0ms' : `${SLIDE_MS}ms`,
      }}
    >
      {onResize && !below && open && (
        <div
          role="separator"
          aria-orientation="vertical"
          aria-label={t('workflows.form.resize')}
          aria-valuenow={Math.round(width)}
          title={t('workflows.form.resize')}
          tabIndex={0}
          className="absolute inset-y-0 left-0 z-10 w-2 cursor-col-resize touch-none outline-none after:absolute after:inset-y-0 after:left-0 after:w-0.5 after:bg-primary after:opacity-0 hover:after:opacity-60 focus-visible:after:opacity-100"
          onPointerDown={(event) => {
            event.preventDefault();
            event.currentTarget.setPointerCapture(event.pointerId);
            setDragging(true);
          }}
          onPointerMove={(event) => {
            if (!dragging) return;
            const right =
              event.currentTarget.parentElement!.getBoundingClientRect().right;
            onResize(right - event.clientX);
          }}
          onPointerUp={() => setDragging(false)}
          onPointerCancel={() => setDragging(false)}
          onKeyDown={(event) => {
            if (event.key === 'ArrowLeft') onResize(width + 20);
            else if (event.key === 'ArrowRight') onResize(width - 20);
            else return;
            event.preventDefault();
          }}
        />
      )}
      <div
        className="h-full border-border/80 bg-muted/50 @max-3xl/editor:border-t @3xl/editor:border-l"
        style={below ? undefined : { width }}
      >
        {(opened || open) && children}
      </div>
    </div>
  );
}
