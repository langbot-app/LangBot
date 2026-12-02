import { useTranslation } from 'react-i18next';
import { Badge } from '@/components/ui/badge';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { cn } from '@/lib/utils';

/** Marks a feature that is still being tested and may change. */
export default function BetaBadge({ className }: { className?: string }) {
  const { t } = useTranslation();
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Badge
          variant="outline"
          aria-label={`${t('common.beta')}: ${t('common.betaHint')}`}
          className={cn(
            'h-4 shrink-0 cursor-help rounded px-1 text-[10px] leading-none font-medium tracking-wide text-amber-700 uppercase border-amber-300/70 bg-amber-50/70 dark:border-amber-700/60 dark:bg-amber-950/30 dark:text-amber-300',
            className,
          )}
        >
          {t('common.beta')}
        </Badge>
      </TooltipTrigger>
      <TooltipContent side="bottom" className="max-w-64">
        {t('common.betaHint')}
      </TooltipContent>
    </Tooltip>
  );
}
