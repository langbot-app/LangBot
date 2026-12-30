import { useTranslation } from 'react-i18next';

import { Badge } from '@/components/ui/badge';
import { cn } from '@/lib/utils';

export default function WorkspacePlanBadge({
  planName,
}: {
  planName?: string | null;
}) {
  const { t } = useTranslation();
  const isPaidPlan =
    Boolean(planName?.trim()) && planName?.trim().toLowerCase() !== 'free';

  return (
    <Badge
      variant="outline"
      className={cn(
        'text-[11px] uppercase',
        isPaidPlan
          ? 'border-transparent bg-(--lb-selection) text-(--lb-link)'
          : 'bg-muted text-muted-foreground',
      )}
    >
      {planName || t('workspace.planUnavailable')}
    </Badge>
  );
}
