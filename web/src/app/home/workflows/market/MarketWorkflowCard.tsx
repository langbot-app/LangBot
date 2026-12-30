import { useTranslation } from 'react-i18next';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import type { LibraryWorkflow } from '@/app/infra/entities/space-share';
import { pickLocale } from '../lib/market';
import { triggerSummary } from './labels';

/** One template-market workflow in a list. */
export default function MarketWorkflowCard({
  item,
  active,
  compact,
  onClick,
}: {
  item: LibraryWorkflow;
  active?: boolean;
  /** One line of description, no badges: for the chooser on the canvas. */
  compact?: boolean;
  onClick: () => void;
}) {
  const { t, i18n } = useTranslation();
  const label = pickLocale(item.label, i18n.language) || item.name;
  const description = pickLocale(item.description, i18n.language);
  return (
    <Button
      type="button"
      variant="ghost"
      aria-pressed={active}
      data-testid={`workflow-market-item-${item.author}-${item.name}`}
      className={cn(
        'h-auto w-full items-start justify-start gap-3 px-3 py-2.5 text-left font-normal whitespace-normal',
        active &&
          'ring-1 ring-(--lb-active-border) bg-(--lb-selection) hover:bg-(--lb-selection)',
      )}
      onClick={onClick}
    >
      <span className="grid size-8 shrink-0 place-items-center rounded-(--lb-radius-button) bg-muted text-base">
        {item.emoji || '🧭'}
      </span>
      <span className="min-w-0 flex-1 space-y-1">
        <span className="flex items-center gap-2">
          <span title={label} className="truncate text-sm font-medium">
            {label}
          </span>
          <span className="ml-auto shrink-0 text-[11px] text-muted-foreground tabular-nums">
            {t('workflows.market.uses', { count: item.use_count })}
          </span>
        </span>
        <span
          className={cn(
            'block text-xs leading-relaxed text-muted-foreground wrap-anywhere',
            compact ? 'line-clamp-1' : 'line-clamp-2',
          )}
        >
          {description}
        </span>
        {!compact && (
          <span className="flex flex-wrap gap-1">
            {triggerSummary(t, item).map((text) => (
              <Badge key={text} variant="secondary" className="font-normal">
                {text}
              </Badge>
            ))}
          </span>
        )}
      </span>
    </Button>
  );
}
