import { useEffect, useState, type ReactNode } from 'react';

const SLIDE_MS = 200;

/** A pane beside the canvas. Its content stays mounted once it has been opened. */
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
      className="h-full shrink-0 overflow-hidden transition-[width] ease-out motion-reduce:transition-none"
      style={{
        width: open ? `min(100%, ${width}px)` : 0,
        transitionDuration: `${SLIDE_MS}ms`,
      }}
    >
      <div className="h-full border-l bg-background" style={{ width }}>
        {(opened || open) && children}
      </div>
    </div>
  );
}
