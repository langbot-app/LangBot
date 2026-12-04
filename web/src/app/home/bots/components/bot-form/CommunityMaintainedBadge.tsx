import { useTranslation } from 'react-i18next';
import { Users } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { cn } from '@/lib/utils';

// Marks adapters whose manifest sets `spec.community_maintained: true`. These
// adapters stay usable but are not maintained or tested by the LangBot team.
export default function CommunityMaintainedBadge({
  className,
}: {
  className?: string;
}) {
  const { t } = useTranslation();
  return (
    <Badge
      variant="outline"
      title={t('bots.communityMaintainedHint')}
      data-testid="community-maintained-badge"
      className={cn(
        'h-5 px-1.5 text-[10px] font-medium text-muted-foreground',
        className,
      )}
    >
      <Users aria-hidden="true" />
      {t('bots.communityMaintainedBadge')}
    </Badge>
  );
}
