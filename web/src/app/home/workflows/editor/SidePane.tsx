import { useEffect, useState, type ReactNode } from 'react';
import { useEditor } from './EditorContext';

const SLIDE_MS = 200;

/**
 * A pane beside the canvas, or below it on phones. Its content stays mounted
 * once it has been opened.
 */
export default function SidePane({
  open,
  width,
  label,
  children,
}: {
  open: boolean;
  width: number;
  label: string;
  children: ReactNode;
}) {
  const { compact: below, short } = useEditor();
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
      className="w-full shrink-0 overflow-hidden transition-[width,height] ease-out motion-reduce:transition-none @3xl/editor:h-full"
      style={{
        ...(below
          ? { height: open ? (short ? '100%' : '58%') : 0 }
          : { width: open ? `min(100%, ${width}px)` : 0 }),
        transitionDuration: `${SLIDE_MS}ms`,
      }}
    >
      <div
        className="h-full bg-background @max-3xl/editor:border-t @3xl/editor:border-l"
        style={below ? undefined : { width }}
      >
        {(opened || open) && children}
      </div>
    </div>
  );
}
