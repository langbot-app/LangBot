import { useEffect, useState } from 'react';
import { LoaderCircle, Square } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { cn } from '@/lib/utils';
import styles from './assistant-glow.module.css';

const LEAVE_MS = 450;

/**
 * The assistant is working here: light along the edges and a veil that takes
 * every click. What it builds stays visible below; only stopping is possible.
 */
export default function AssistantGlow({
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
      data-testid="assistant-glow"
      data-active={active}
      className={cn(
        'absolute inset-0 z-30 overflow-hidden',
        active ? 'cursor-wait touch-none' : 'pointer-events-none',
        styles.veil,
        !active && styles.leaving,
      )}
      onContextMenu={(event) => event.preventDefault()}
    >
      <div aria-hidden="true" className={styles.halo}>
        <i />
      </div>
      <div aria-hidden="true" className={styles.rim}>
        <i />
      </div>
      {active && (
        <Card
          role="status"
          data-testid="workflow-draft"
          className={cn(
            'absolute bottom-6 left-1/2 max-w-[calc(100%-2rem)] -translate-x-1/2 flex-row items-center gap-2.5 rounded-full py-1.5 pr-1.5 pl-4 text-sm whitespace-nowrap shadow-lg',
            styles.pill,
          )}
        >
          <LoaderCircle className="size-4 shrink-0 animate-spin text-primary motion-reduce:animate-none" />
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
