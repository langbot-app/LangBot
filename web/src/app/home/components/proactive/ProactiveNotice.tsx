import { useEffect, useState } from 'react';
import { ExternalLink, Info, TriangleAlert } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { backendClient } from '@/app/infra/http';
import type { Adapter, ProactiveMessaging } from '@/app/infra/entities/api';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { Button } from '@/components/ui/button';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { cn } from '@/lib/utils';

let adapters: Promise<Adapter[]> | null = null;

/** The adapters once per page; their proactive-messaging facts do not change while it is open. */
function loadAdapters() {
  adapters ??= backendClient
    .getAdapters()
    .then((response) => response.adapters ?? [])
    .catch(() => {
      adapters = null;
      return [];
    });
  return adapters;
}

export function useProactiveMessaging(adapter?: string | null) {
  const [info, setInfo] = useState<ProactiveMessaging | null>(null);
  useEffect(() => {
    let current = true;
    setInfo(null);
    if (!adapter) return;
    void loadAdapters().then((list) => {
      if (current)
        setInfo(
          list.find((item) => item.name === adapter)?.spec.proactive ?? null,
        );
    });
    return () => {
      current = false;
    };
  }, [adapter]);
  return info;
}

function Notes({ info }: { info: ProactiveMessaging }) {
  const { t } = useTranslation();
  return (
    <>
      <ul className="list-disc space-y-1 pl-4">
        {info.notes.map((note, index) => (
          <li key={index}>{extractI18nObject(note)}</li>
        ))}
      </ul>
      <p className="flex flex-wrap items-center gap-x-2 text-[11px] opacity-80">
        {t('proactive.checked', { date: info.checked })}
        {info.source && (
          <a
            href={info.source}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-0.5 underline underline-offset-2"
          >
            {t('proactive.source')}
            <ExternalLink className="size-3" />
          </a>
        )}
      </p>
    </>
  );
}

/**
 * Whether a bot on this platform may write first (scheduled tasks, reminders, workflow
 * sends). Limited platforms are spelled out; open ones get a quiet line with details on demand.
 */
export default function ProactiveNotice({
  adapter,
  className,
}: {
  adapter?: string | null;
  className?: string;
}) {
  const { t } = useTranslation();
  const info = useProactiveMessaging(adapter);
  if (!info || info.level === 'unknown' || info.notes.length === 0) return null;
  if (info.level === 'limited') {
    return (
      <div
        role="note"
        data-testid="proactive-notice"
        className={cn(
          'space-y-1.5 rounded-md border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-900 dark:text-amber-200',
          className,
        )}
      >
        <p className="flex items-center gap-1.5 font-medium">
          <TriangleAlert className="size-3.5 shrink-0" />
          {t('proactive.limited')}
        </p>
        <Notes info={info} />
      </div>
    );
  }
  return (
    <div
      data-testid="proactive-notice"
      className={cn(
        'flex items-center gap-1 text-xs text-muted-foreground',
        className,
      )}
    >
      <span>{t('proactive.open')}</span>
      <Popover>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-6 text-muted-foreground"
            aria-label={t('proactive.details')}
          >
            <Info className="size-3.5" />
          </Button>
        </PopoverTrigger>
        <PopoverContent
          align="start"
          collisionPadding={8}
          className="w-[min(22rem,calc(100vw-1rem))] space-y-2 text-xs"
        >
          <Notes info={info} />
        </PopoverContent>
      </Popover>
    </div>
  );
}
