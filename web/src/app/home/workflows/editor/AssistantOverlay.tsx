import { useEffect, useState } from 'react';
import { RiMagicLine } from '@remixicon/react';
import { Square } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { cn } from '@/lib/utils';
import styles from './assistant-overlay.module.css';

const LEAVE_MS = 450;

/**
 * The assistant is drafting here: a dashed frame, and every click ends on it.
 * What it builds stays visible below; only stopping is possible.
 */
export default function AssistantOverlay({
  active,
  steps,
  checking,
  dirty,
  onStop,
}: {
  active: boolean;
  steps: number;
  checking: boolean;
  dirty: boolean;
  onStop: () => void;
}) {
  const { t } = useTranslation();
  // It stays for a moment to fade out.
  const [shown, setShown] = useState(active);
  useEffect(() => {
    if (active) {
      setShown(true);
      return;
    }
    const timer = setTimeout(() => setShown(false), LEAVE_MS);
    return () => clearTimeout(timer);
  }, [active]);
  if (!active && !shown) return null;
  return (
    <div
      data-testid="assistant-overlay"
      data-active={active}
      className={cn(
        'absolute inset-0 z-30 overflow-hidden',
        active ? 'cursor-wait touch-none' : 'pointer-events-none',
        styles.veil,
        !active && styles.leaving,
      )}
      onContextMenu={(event) => event.preventDefault()}
    >
      <svg aria-hidden="true" className={styles.frame}>
        <rect width="100%" height="100%" rx="12" />
      </svg>
      {active && (
        <Card
          role="status"
          data-testid="workflow-draft"
          className={cn(
            'absolute bottom-6 left-1/2 max-w-[calc(100%-2rem)] -translate-x-1/2 flex-row items-center gap-2.5 rounded-full py-1.5 pr-1.5 pl-4 text-sm whitespace-nowrap shadow-lg',
            styles.pill,
          )}
        >
          <RiMagicLine
            aria-hidden="true"
            className={cn('size-4 shrink-0 text-[#2288ee]', styles.mark)}
          />
          <span className="min-w-0 truncate">
            <span className="font-medium">
              {t(
                checking
                  ? 'workflows.ai.checking'
                  : steps
                    ? 'workflows.ai.drafting'
                    : 'workflows.ai.preparing',
                { count: steps },
              )}
            </span>
            {dirty && (
              <span className="text-xs text-muted-foreground @max-3xl/editor:hidden">
                {' '}
                {t('workflows.ai.draftDirty')}
              </span>
            )}
          </span>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            className="h-8 shrink-0 rounded-full px-3 text-xs @max-3xl/editor:h-9"
            onClick={onStop}
          >
            <Square className="size-3 fill-current" />
            {t('workflows.ai.stop')}
          </Button>
        </Card>
      )}
    </div>
  );
}
