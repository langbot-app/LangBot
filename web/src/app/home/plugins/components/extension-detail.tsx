import { useState, type ReactNode } from 'react';
import { useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { type LucideIcon, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog';
import { TabsList, TabsTrigger } from '@/components/ui/tabs';

export function PluginRuntimeStatus({
  status,
  enabled,
}: {
  status?: string;
  enabled?: boolean;
}) {
  const { t } = useTranslation();
  if (status === 'tombstoned' || (!status && enabled !== false)) return null;
  const disabled = enabled === false;
  const running = status === 'initialized' && !disabled;
  return (
    <span className="ml-auto inline-flex items-center gap-1.5 text-xs text-muted-foreground">
      <span
        className={`size-1.5 rounded-full ${running ? 'bg-emerald-500' : disabled ? 'bg-muted-foreground' : 'bg-amber-500'}`}
      />
      {disabled
        ? t('extensionUx.disabled')
        : running
          ? t('extensionUx.running')
          : t('extensionUx.starting')}
    </span>
  );
}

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
  children,
  open,
  onOpenChange,
}: {
  title: string;
  hint: string;
  children: ReactNode;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
}) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border/70 pb-5 pt-5">
      <div className="min-w-0 grow basis-40 space-y-1 wrap-anywhere">
        <p className="text-sm font-medium">{title}</p>
        <p className="text-sm text-muted-foreground">{hint}</p>
      </div>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogTrigger asChild>
          <Button
            type="button"
            variant="outline"
            className="text-destructive hover:text-destructive"
          >
            <Trash2 />
            {t('common.delete')}
          </Button>
        </DialogTrigger>
        {children}
      </Dialog>
    </div>
  );
}

export function ExtensionDeletePrompt({
  title,
  name,
  description,
  onConfirm,
}: {
  title: string;
  name: string;
  description: string;
  onConfirm: () => Promise<void>;
}) {
  const { t } = useTranslation();
  const [pending, setPending] = useState(false);

  return (
    <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-md">
      <DialogHeader className="text-left">
        <DialogTitle className="pr-6 leading-snug wrap-anywhere">
          {title}
        </DialogTitle>
        <DialogDescription className="wrap-anywhere">
          <span className="mb-1 block font-medium text-foreground">{name}</span>
          {description}
        </DialogDescription>
      </DialogHeader>
      <DialogFooter className="flex-row flex-wrap justify-end">
        <DialogClose asChild>
          <Button variant="outline" disabled={pending}>
            {t('common.cancel')}
          </Button>
        </DialogClose>
        <Button
          variant="destructive"
          disabled={pending}
          onClick={async () => {
            setPending(true);
            try {
              await onConfirm();
            } finally {
              setPending(false);
            }
          }}
        >
          {pending ? t('plugins.deleting') : t('common.confirmDelete')}
        </Button>
      </DialogFooter>
    </DialogContent>
  );
}
