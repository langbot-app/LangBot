import { useState, type ReactNode } from 'react';
import { useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { type LucideIcon, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { TabsList, TabsTrigger } from '@/components/ui/tabs';

export function ExtensionHeading({
  title,
  type,
  icon: Icon,
  iconUrl,
  description,
  metadata,
  actions,
}: {
  title: string;
  type: string;
  icon: LucideIcon;
  iconUrl?: string;
  description?: string;
  metadata?: ReactNode;
  actions?: ReactNode;
}) {
  const [failed, setFailed] = useState<string>();
  return (
    <header className="flex min-w-0 flex-wrap items-center justify-between gap-3 pb-5">
      <div className="flex min-w-0 grow basis-72 items-center gap-3">
        {iconUrl && iconUrl !== failed ? (
          <img
            src={iconUrl}
            className="size-11 shrink-0 rounded-xl object-contain @lg:size-14"
            alt=""
            onError={() => setFailed(iconUrl)}
          />
        ) : (
          <span className="grid size-11 shrink-0 place-items-center rounded-(--lb-radius-card) bg-muted text-(--lb-link) @lg:size-14">
            <Icon className="size-6" aria-hidden />
          </span>
        )}
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
            <span>{type}</span>
            {metadata}
          </div>
          <h1 className="text-[24px] leading-tight font-semibold tracking-tight wrap-anywhere @lg:text-[28px]">
            {title}
          </h1>
        </div>
      </div>
      <div className="flex min-w-0 flex-wrap items-center gap-2 empty:hidden [&_button]:max-w-full [&_button]:whitespace-normal">
        {actions}
      </div>
      {description && (
        <p
          className="line-clamp-2 w-full text-sm leading-relaxed text-muted-foreground wrap-anywhere"
          title={description}
        >
          {description}
        </p>
      )}
    </header>
  );
}

export function ExtensionTabs({ tabs }: { tabs: [string, string][] }) {
  return (
    <TabsList className="mb-3 h-auto max-w-full shrink-0 flex-wrap justify-start gap-0.5">
      {tabs.map(([value, label]) => (
        <TabsTrigger
          key={value}
          value={value}
          className="min-h-8 flex-none px-2.5 @lg:px-4"
        >
          {label}
        </TabsTrigger>
      ))}
    </TabsList>
  );
}

export function useExtensionTab(fallback: string) {
  const [params, setParams] = useSearchParams();
  const tab = params.get('tab') || fallback;
  function select(value: string) {
    const next = new URLSearchParams(params);
    next.set('tab', value);
    setParams(next, { replace: true });
  }
  return { tab, select };
}

export function ExtensionDelete({
  title,
  hint,
  onDelete,
}: {
  title: string;
  hint: string;
  onDelete: () => void;
}) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 pb-5 pt-6">
      <div className="min-w-0 grow basis-56 space-y-1 wrap-anywhere">
        <p className="text-sm font-medium">{title}</p>
        <p className="text-sm text-muted-foreground">{hint}</p>
      </div>
      <Button
        type="button"
        variant="outline"
        className="text-destructive hover:text-destructive"
        onClick={onDelete}
      >
        <Trash2 />
        {t('common.delete')}
      </Button>
    </div>
  );
}
