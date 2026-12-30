import AdapterIcon from './AdapterIcon';
import { Check } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { cn } from '@/lib/utils';
import CommunityMaintainedBadge from './CommunityMaintainedBadge';
import type { IChooseAdapterEntity } from './ChooseEntity';

export default function PlatformChoice({
  adapter,
  description,
  selected,
  onSelect,
}: {
  adapter: IChooseAdapterEntity;
  description?: string;
  selected: boolean;
  onSelect: (name: string) => void;
}) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      onClick={() => onSelect(adapter.value)}
      aria-pressed={selected}
      title={description}
      className={cn(
        'flex min-h-[76px] min-w-0 cursor-pointer items-center gap-3 rounded-2xl border border-transparent bg-muted p-3.5 text-left transition-colors hover:bg-(--lb-selection) focus-visible:outline-2 focus-visible:outline-ring',
        selected &&
          'border-[var(--lb-active-border)] bg-[var(--lb-selection)] shadow-[var(--lb-shadow-selected-card)]',
      )}
    >
      <AdapterIcon
        name={adapter.value}
        className={cn(
          'size-9 shrink-0 rounded-xl object-contain',
          adapter.legacy && 'grayscale',
        )}
      />
      <span className="min-w-0 flex-1">
        <span className="block break-words text-sm font-medium">
          {adapter.label}
        </span>
        {adapter.legacy && (
          <span className="mr-2 text-xs text-amber-800 dark:text-amber-200">
            {t('bots.legacyAdapterBadge')}
          </span>
        )}
        {adapter.communityMaintained && (
          <CommunityMaintainedBadge className="mt-1" />
        )}
      </span>
      {selected && (
        <Check aria-hidden className="size-4 shrink-0 text-[var(--lb-link)]" />
      )}
    </button>
  );
}
