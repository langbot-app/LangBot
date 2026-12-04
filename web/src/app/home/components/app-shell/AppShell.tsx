import { useEffect, useRef, useState, type ReactNode } from 'react';
import { SidebarProvider } from '@/components/ui/sidebar';
import { ShellBarContext } from './shell-bar';

const SIDEBAR_STORAGE_KEY = 'sidebar_state';
// Below this width the pages need the room of the full sidebar.
const ROOMY = 1100;

/**
 * The application is one surface on an outer layer. The outer layer holds what
 * stays with the user on every page: the bar at the bottom and, beside the
 * surface, the assistant.
 */
export default function AppShell({
  children,
  barStart,
  side,
}: {
  children: ReactNode;
  barStart: ReactNode;
  side: ReactNode;
}) {
  const surface = useRef<HTMLDivElement>(null);
  const [barEnd, setBarEnd] = useState<HTMLElement | null>(null);
  const [roomy, setRoomy] = useState(true);
  const [preferred, setPreferred] = useState(
    () => localStorage.getItem(SIDEBAR_STORAGE_KEY) !== 'false',
  );
  // Opening the sidebar while there is little room lasts until that changes.
  const [openAnyway, setOpenAnyway] = useState(false);

  useEffect(() => {
    if (!surface.current) return;
    let frame = 0;
    const observer = new ResizeObserver(([entry]) => {
      const { width } = entry.contentRect;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        // Without the assistant beside it, the window decides as before.
        const next = width >= ROOMY || width >= window.innerWidth - 32;
        setRoomy(next);
        if (next) setOpenAnyway(false);
      });
    });
    observer.observe(surface.current);
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
    };
  }, []);

  return (
    <SidebarProvider
      className="flex-col bg-sidebar"
      open={roomy ? preferred : openAnyway}
      remember={roomy}
      onOpenChange={roomy ? setPreferred : setOpenAnyway}
    >
      <div className="relative flex min-h-0 flex-1 md:px-2 md:pt-2">
        <div
          ref={surface}
          data-slot="app-surface"
          className="relative isolate flex min-w-0 flex-1 overflow-hidden border-b bg-background [--sidebar-accent:var(--accent)] [--sidebar:var(--background)] md:rounded-xl md:border md:shadow-sm"
        >
          {children}
        </div>
        <ShellBarContext.Provider value={barEnd}>
          {side}
        </ShellBarContext.Provider>
      </div>
      <footer
        data-slot="app-bar"
        className="flex shrink-0 items-center gap-2 px-2 py-1.5 pb-[max(0.375rem,env(safe-area-inset-bottom))] md:px-3"
      >
        <div className="flex min-w-0 flex-1 items-center">{barStart}</div>
        <div ref={setBarEnd} className="flex shrink-0 items-center" />
      </footer>
    </SidebarProvider>
  );
}
