import { useState } from 'react';
import { Eye, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useLocation } from 'react-router-dom';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { currentPage, type CurrentPage } from './page-context';

/** The page that goes along with the next message, unless left out. */
export function useMessagePage() {
  const { pathname, search } = useLocation();
  const place = `${pathname}?${new URLSearchParams(search).get('id') ?? ''}`;
  const [leftOut, setLeftOut] = useState<string | null>(null);
  const included = leftOut !== place;
  return {
    place: included ? { pathname, search } : null,
    /** Read when sending: selection and edits change without navigation. */
    page: (): CurrentPage | null => (included ? currentPage() : null),
    leaveOut: () => setLeftOut(place),
  };
}

export default function PageChip({
  place,
  onLeaveOut,
}: {
  place: { pathname: string; search: string };
  onLeaveOut: () => void;
}) {
  const { t } = useTranslation();
  const { detailEntityName } = useSidebarData();
  const page = currentPage(place.pathname, place.search);
  if (!page?.id || !detailEntityName) return null;
  return (
    <Badge
      variant="outline"
      className="max-w-full gap-1 bg-background py-0 pr-0.5 font-normal text-muted-foreground"
      data-testid="assistant-page"
    >
      <Eye />
      <span className="truncate">
        {t('assistant.viewing', { name: detailEntityName })}
      </span>
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="size-5 rounded-sm"
        aria-label={t('assistant.leaveOutPage')}
        title={t('assistant.leaveOutPage')}
        onClick={onLeaveOut}
      >
        <X className="size-3" />
      </Button>
    </Badge>
  );
}
