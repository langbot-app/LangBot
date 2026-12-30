import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { ArrowRight, Check } from 'lucide-react';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { Skeleton } from '@/components/ui/skeleton';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';

/** Configured enablement only. Never infer delivery or runtime health from a Bot switch. */
export function BotActivity({
  selected,
  onChange,
}: {
  selected: string[];
  onChange: (ids: string[]) => void;
}) {
  const { bots, listStatus, refreshBots } = useSidebarData();
  const { t } = useTranslation();
  const ready = listStatus.bots === 'ready';
  return (
    <section
      data-testid="dashboard-bots"
      className="min-w-0 flex-1 px-4 pt-4 pb-3"
    >
      <div className="mb-2 flex items-center justify-between gap-2">
        <h2 className="text-base font-semibold">{t('bots.title')}</h2>
        <Link
          className="inline-flex min-h-7 items-center gap-1 text-sm font-medium text-(--lb-link) hover:underline"
          to="/home/bots"
        >
          {t('monitoring.filters.allBots')}
          <ArrowRight className="size-4" />
        </Link>
      </div>
      {!ready ? (
        listStatus.bots === 'error' ? (
          <Button
            variant="outline"
            size="sm"
            onClick={() => void refreshBots()}
          >
            {t('common.retry')}
          </Button>
        ) : (
          <Skeleton className="h-14" />
        )
      ) : bots.length === 0 ? (
        <div className="flex min-h-20 items-center gap-3 text-sm text-muted-foreground">
          <img src="/brand/bots.svg" className="size-9" alt="" />
          {t('workspaceUx.bots')}
        </div>
      ) : (
        <div
          className="max-h-36 space-y-1 overflow-y-auto overscroll-contain"
          role="group"
          aria-label={t('monitoring.filters.selectBot')}
        >
          {[...bots]
            .sort((a, b) => Number(!!b.enabled) - Number(!!a.enabled))
            .map((bot) => {
              const active = selected.includes(bot.id);
              return (
                <button
                  key={bot.id}
                  type="button"
                  aria-pressed={active}
                  onClick={() =>
                    onChange(
                      active
                        ? selected.filter((id) => id !== bot.id)
                        : [bot.id],
                    )
                  }
                  title={t('monitoring.filters.selectBot') + ' · ' + bot.name}
                  className={cn(
                    'flex min-h-11 w-full cursor-pointer items-center gap-2 rounded-(--lb-radius-button) px-2 text-left text-sm focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring',
                    active
                      ? 'bg-(--lb-selection) text-(--lb-link)'
                      : 'hover:bg-accent',
                  )}
                >
                  <img
                    src={bot.iconURL || '/brand/bots.svg'}
                    alt=""
                    className="size-6 shrink-0 rounded-md object-contain"
                    onError={(event) => {
                      if (!event.currentTarget.src.endsWith('/brand/bots.svg'))
                        event.currentTarget.src = '/brand/bots.svg';
                    }}
                  />
                  <span className="min-w-0 flex-1 truncate font-medium">
                    {bot.name}
                  </span>
                  {active && <Check className="size-4 shrink-0" aria-hidden />}
                  <span className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
                    <span
                      aria-hidden
                      className={cn(
                        'size-1.5 rounded-full',
                        bot.enabled
                          ? 'bg-emerald-600 dark:bg-emerald-400'
                          : 'bg-muted-foreground/60',
                      )}
                    />
                    {t(
                      bot.enabled
                        ? 'bots.enableConfirmed'
                        : 'bots.disableConfirmed',
                    )}
                  </span>
                </button>
              );
            })}
        </div>
      )}
    </section>
  );
}
