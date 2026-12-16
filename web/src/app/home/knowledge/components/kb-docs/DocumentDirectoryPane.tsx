import { type ReactNode, useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

const STORAGE_KEY = 'langbot-knowledge-directory-width';
const DEFAULT_WIDTH = 240;
const MIN_WIDTH = 180;
// The desktop directory appears at 768px. Leave at least half for the document.
const MAX_WIDTH = 384;

function clampWidth(width: number) {
  return Math.round(Math.min(MAX_WIDTH, Math.max(MIN_WIDTH, width)));
}

function initialWidth() {
  try {
    const saved = Number(localStorage.getItem(STORAGE_KEY));
    if (Number.isFinite(saved) && saved > 0) return clampWidth(saved);
  } catch {
    // The pane still works when browser storage is disabled.
  }
  return DEFAULT_WIDTH;
}

export default function DocumentDirectoryPane({
  children,
}: {
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const id = useId();
  const [width, setWidth] = useState(initialWidth);
  const [dragging, setDragging] = useState(false);
  const start = useRef({ x: 0, width, direction: 1 });

  useEffect(() => {
    if (dragging) return;
    try {
      localStorage.setItem(STORAGE_KEY, String(width));
    } catch {
      // Retain the current width in memory only.
    }
  }, [dragging, width]);

  return (
    <div
      className="relative hidden shrink-0 border-e border-border/75 @3xl/reader:block"
      style={{ width }}
    >
      <div id={id} className="h-full">
        {children}
      </div>
      <div
        role="separator"
        tabIndex={0}
        aria-label={t('knowledge.resizeDirectory')}
        title={t('knowledge.resizeDirectory')}
        aria-controls={id}
        aria-orientation="vertical"
        aria-valuemin={MIN_WIDTH}
        aria-valuemax={MAX_WIDTH}
        aria-valuenow={width}
        data-dragging={dragging}
        className="absolute inset-y-0 -end-1.5 z-10 flex w-3 cursor-col-resize touch-none select-none justify-center outline-none after:w-0.5 after:bg-primary after:opacity-0 after:transition-opacity hover:after:opacity-60 focus-visible:after:opacity-100 data-[dragging=true]:after:opacity-100"
        onPointerDown={(event) => {
          if (event.button !== 0 || !event.isPrimary) return;
          event.preventDefault();
          event.currentTarget.setPointerCapture(event.pointerId);
          start.current = {
            x: event.clientX,
            width,
            direction:
              getComputedStyle(event.currentTarget).direction === 'rtl'
                ? -1
                : 1,
          };
          setDragging(true);
        }}
        onPointerMove={(event) => {
          if (
            !event.isPrimary ||
            !event.currentTarget.hasPointerCapture(event.pointerId)
          )
            return;
          const origin = start.current;
          setWidth(
            clampWidth(
              origin.width + (event.clientX - origin.x) * origin.direction,
            ),
          );
        }}
        onLostPointerCapture={(event) => {
          if (event.isPrimary) setDragging(false);
        }}
        onDoubleClick={() => setWidth(DEFAULT_WIDTH)}
        onKeyDown={(event) => {
          const step =
            getComputedStyle(event.currentTarget).direction === 'rtl'
              ? -16
              : 16;
          if (event.key === 'ArrowLeft') setWidth(clampWidth(width - step));
          else if (event.key === 'ArrowRight')
            setWidth(clampWidth(width + step));
          else if (event.key === 'Home') setWidth(MIN_WIDTH);
          else if (event.key === 'End') setWidth(MAX_WIDTH);
          else return;
          event.preventDefault();
        }}
      />
    </div>
  );
}
