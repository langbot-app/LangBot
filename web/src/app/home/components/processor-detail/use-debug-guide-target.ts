import { useEffect, useState } from 'react';

// The assistant can collapse a split view even on a wide screen. When the
// debug panel is hidden the tour should point at the button that opens it.
export function useDebugGuideTarget(enabled: boolean, panel: string) {
  const [singlePane, setSinglePane] = useState(false);
  const toggle = '[data-testid="processor-toggle-panel"]';
  useEffect(() => {
    if (!enabled) return;
    const button = document.querySelector(toggle);
    if (!button) return;
    const observer = new ResizeObserver(() =>
      setSinglePane(button.getClientRects().length > 0),
    );
    observer.observe(button);
    return () => observer.disconnect();
  }, [enabled]);
  return singlePane ? toggle : panel;
}
