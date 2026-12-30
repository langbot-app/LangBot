import { useEffect, useRef, useState } from 'react';
import { useBotLogs } from '../use-bot-logs';
import { Input } from '@/components/ui/input';
import { Link } from 'react-router-dom';
import { uiLocale } from '@/i18n/locale';
import { Switch } from '@/components/ui/switch';
import { Button } from '@/components/ui/button';
import { BotLogCard } from './BotLogCard';
import { ScrollText, Search, ArrowUpRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';

const levels = ['info', 'warning', 'error', 'debug'];
export function BotLogListComponent({
  botId,
  autoExpandImages = false,
  hideDetailedLogsLink = false,
  hideToolbar = false,
  onMessageReceived,
  onLogUpdate,
}: {
  botId: string;
  /** When true, log entries with images are rendered expanded by default */
  autoExpandImages?: boolean;
  /** When true, hides the "View Detailed Logs" navigation button */
  hideDetailedLogsLink?: boolean;
  /** When true, hides the entire toolbar (auto-refresh, level filter, detailed logs link) */
  hideToolbar?: boolean;
  /** Called after an inbound person/group message appears in the bot log. */
  onMessageReceived?: () => void;
  onLogUpdate?: (summary: { error: boolean; imageId?: number }) => void;
}) {
  const { t } = useTranslation();

  const { logs, live, toggle, loadMore, hasMore, loading, failed, retry } =
    useBotLogs(botId, onMessageReceived);
  const [query, setQuery] = useState('');
  const [selected, setSelected] = useState<string[]>(levels.slice(0, 3));
  const callback = useRef(onLogUpdate);
  callback.current = onLogUpdate;
  const newestError = logs[0]?.level?.toLowerCase() === 'error';
  const imageId = logs.find((log) => log.images.length)?.seq_id;
  useEffect(() => {
    callback.current?.({ error: newestError, imageId });
  }, [newestError, imageId]);
  const search = query.trim().toLocaleLowerCase(uiLocale());
  const matches = logs.filter(
    (log) =>
      selected.includes(log.level.toLowerCase()) &&
      (!search ||
        [log.text, log.message_session_id].some((value) =>
          value?.toLocaleLowerCase(uiLocale()).includes(search),
        )),
  );
  const list = useRef<HTMLDivElement>(null);
  return (
    <div className="@container/log flex h-full min-h-0 flex-col gap-3">
      {!hideToolbar && (
        <>
          <div className="flex flex-wrap items-center gap-2">
            <div className="relative min-w-0 flex-1 basis-52 @lg/log:max-w-sm">
              <Search
                aria-hidden
                className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground"
              />
              <Input
                aria-label={t('indexUx.searchLogs')}
                type="search"
                placeholder={t('indexUx.searchLogs')}
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                className="pl-9"
              />
            </div>
            <label className="inline-flex min-h-9 cursor-pointer items-center gap-2 px-1 text-sm text-muted-foreground">
              <Switch
                checked={live}
                disabled={loading}
                onCheckedChange={(value) => {
                  if (value) list.current?.scrollTo({ top: 0 });
                  toggle(value);
                }}
              />
              {t('bots.enableAutoRefresh')}
            </label>
            {!hideDetailedLogsLink && (
              <Button size="sm" className="ml-auto" variant="outline" asChild>
                <Link
                  to={
                    '/home/monitoring?view=records&from=bot&botId=' +
                    encodeURIComponent(botId)
                  }
                >
                  {t('indexUx.runs')} <ArrowUpRight />
                </Link>
              </Button>
            )}
          </div>
          <div className="flex flex-wrap items-center justify-between gap-1">
            <div
              role="group"
              aria-label={t('bots.logLevel')}
              className="flex flex-wrap items-center gap-1"
            >
              {levels.map((level) => (
                <button
                  type="button"
                  key={level}
                  aria-pressed={selected.includes(level)}
                  onClick={() =>
                    setSelected((current) =>
                      current.includes(level)
                        ? current.filter((l) => l !== level)
                        : [...current, level],
                    )
                  }
                  className="min-h-8 cursor-pointer rounded-xl px-3 text-xs font-semibold text-muted-foreground hover:bg-muted focus-visible:outline-ring aria-pressed:bg-(--lb-selection) aria-pressed:text-(--lb-link)"
                >
                  {level.toUpperCase()}
                </button>
              ))}
            </div>
          </div>
        </>
      )}
      {failed && (
        <div role="alert" className="flex flex-wrap items-center gap-3 text-sm">
          {t('common.loadFailedTitle')}
          <Button size="sm" variant="outline" onClick={retry}>
            {t('common.retry')}
          </Button>
        </div>
      )}
      <div
        ref={list}
        className="min-h-0 flex-1 overflow-y-auto overscroll-contain"
        onScroll={(event) => {
          if (live && !loading && event.currentTarget.scrollTop > 8)
            toggle(false);
        }}
      >
        {!matches.length && !failed && (
          <div
            className="flex min-h-32 flex-col items-center justify-center gap-3 text-sm text-muted-foreground"
            role="status"
          >
            <ScrollText className="size-6" />
            {loading
              ? t('common.loading')
              : logs.length
                ? t('indexUx.noMatches')
                : t('bots.noLogs')}
            {!!logs.length && (
              <Button
                variant="outline"
                size="sm"
                onClick={() => {
                  setQuery('');
                  setSelected(levels);
                }}
              >
                {t('monitoring.filters.reset')}
              </Button>
            )}
          </div>
        )}
        <div className="space-y-1">
          {matches.map((log) => (
            <BotLogCard
              key={log.seq_id}
              botLog={log}
              allowDiagnosis={
                !hideToolbar && log.level.toLowerCase() === 'error'
              }
              defaultExpanded={autoExpandImages && log.images.length > 0}
            />
          ))}
        </div>
        {hasMore && !failed && (
          <div className="flex justify-center py-3">
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={loading}
              onClick={loadMore}
            >
              {t('agents.eventProcessor.loadMore')}
            </Button>
          </div>
        )}
      </div>
    </div>
  );
}
