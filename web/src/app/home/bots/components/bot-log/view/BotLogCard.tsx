import { AssistantAction } from '@/app/home/components/assistant/AssistantAction';
import { useState } from 'react';
import { BotLog } from '@/app/infra/http/requestParam/bots/GetBotLogsResponse';
import { httpClient } from '@/app/infra/http/HttpClient';
import { PhotoProvider } from 'react-photo-view';
import { useTranslation } from 'react-i18next';
import { Check, ChevronDown, ChevronRight, Copy } from 'lucide-react';
import { toast } from 'sonner';
import { cn } from '@/lib/utils';
import { copyToClipboard } from '@/app/utils/clipboard';

const LEVEL_STYLES: Record<string, string> = {
  error: 'bg-red-100 text-red-700 dark:bg-red-900/30 dark:text-red-400',
  warning:
    'bg-orange-100 text-orange-700 dark:bg-orange-900/30 dark:text-orange-400',
  info: 'bg-(--lb-selection) text-(--lb-link)',
  debug: 'bg-muted text-muted-foreground',
};

const SHORT_TEXT_LIMIT = 120;

export function BotLogCard({
  botLog,
  defaultExpanded = false,
  allowDiagnosis = false,
}: {
  botLog: BotLog;
  defaultExpanded?: boolean;
  allowDiagnosis?: boolean;
}) {
  const { t } = useTranslation();
  const baseURL = httpClient.getBaseUrl();
  const [copied, setCopied] = useState(false);
  const [expanded, setExpanded] = useState(defaultExpanded);

  function copySessionId() {
    const text = botLog.message_session_id;
    copyToClipboard(text)
      .then((ok) => {
        if (ok) {
          setCopied(true);
          setTimeout(() => setCopied(false), 2000);
          toast.success(t('common.copySuccess'));
        } else {
          toast.error(t('common.copyFailed'));
        }
      })
      .catch(() => {
        toast.error(t('common.copyFailed'));
      });
  }

  function formatTime(timestamp: number) {
    const now = new Date();
    const date = new Date(timestamp * 1000);
    const hours = date.getHours().toString().padStart(2, '0');
    const minutes = date.getMinutes().toString().padStart(2, '0');

    const isToday = now.toDateString() === date.toDateString();
    const yesterday = new Date(now);
    yesterday.setDate(yesterday.getDate() - 1);
    const isYesterday = yesterday.toDateString() === date.toDateString();
    const isThisYear = now.getFullYear() === date.getFullYear();

    if (isToday) return `${hours}:${minutes}`;
    if (isYesterday) return `${t('bots.yesterday')} ${hours}:${minutes}`;
    if (isThisYear)
      return t('bots.dateFormat', {
        month: date.getMonth() + 1,
        day: date.getDate(),
      });
    return t('bots.earlier');
  }

  const needsExpand =
    botLog.text.length > SHORT_TEXT_LIMIT || botLog.images.length > 0;
  const levelStyle =
    LEVEL_STYLES[botLog.level.toLowerCase()] ?? LEVEL_STYLES.debug;

  return (
    <div className="rounded-xl px-2 py-4 transition-colors hover:bg-muted/50 @lg/log:px-4">
      {/* Header: level badge, session id, expand toggle, timestamp */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          {/* Level badge */}
          <span
            className={cn(
              'inline-flex shrink-0 items-center rounded-lg px-2 py-1 text-xs font-medium uppercase leading-none',
              levelStyle,
            )}
          >
            {botLog.level}
          </span>

          {/* Session ID */}
          {botLog.message_session_id && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                copySessionId();
              }}
              title={t('common.clickToCopy')}
              className="inline-flex items-center gap-1 rounded bg-muted px-1.5 py-0.5 text-xs font-mono text-muted-foreground hover:bg-accent hover:text-accent-foreground transition-colors truncate max-w-40 cursor-pointer"
            >
              {copied ? (
                <Check className="size-3 shrink-0 text-green-600" />
              ) : (
                <Copy className="size-3 shrink-0" />
              )}
              <span className="truncate">{botLog.message_session_id}</span>
            </button>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {allowDiagnosis &&
            Number.isFinite(new Date(botLog.timestamp * 1000).getTime()) && (
              <AssistantAction
                task="diagnose"
                reference={t('indexUx.logRef', {
                  time: new Date(botLog.timestamp * 1000).toISOString(),
                  level: 'ERROR',
                })}
              />
            )}
          {needsExpand && (
            <button
              type="button"
              aria-expanded={expanded}
              onClick={() => setExpanded(!expanded)}
              className="flex items-center gap-0.5 text-xs text-muted-foreground hover:text-foreground transition-colors"
            >
              {expanded ? (
                <>
                  <ChevronDown className="size-3" />
                  {t('bots.collapse')}
                </>
              ) : (
                <>
                  <ChevronRight className="size-3" />
                  {t('bots.viewDetails')}
                </>
              )}
            </button>
          )}
          <span className="text-xs text-muted-foreground tabular-nums">
            {formatTime(botLog.timestamp)}
          </span>
        </div>
      </div>

      {/* Log text */}
      <div className="mt-2 text-sm leading-relaxed text-foreground whitespace-pre-wrap break-words wrap-anywhere">
        {expanded
          ? botLog.text
          : botLog.text.length > SHORT_TEXT_LIMIT
            ? botLog.text.slice(0, SHORT_TEXT_LIMIT) + '...'
            : botLog.text}
      </div>

      {/* Images (expanded) */}
      {expanded && botLog.images.length > 0 && (
        <PhotoProvider>
          <div className="flex flex-wrap gap-2 mt-2.5">
            {botLog.images.map((item) => (
              <img
                key={item}
                src={`${baseURL}/api/v1/files/image/${item}`}
                alt=""
                className="max-w-full @md/log:max-w-xs rounded-xl cursor-pointer hover:opacity-90 transition-opacity"
              />
            ))}
          </div>
        </PhotoProvider>
      )}

      {/* Image count hint (collapsed) */}
      {!expanded && botLog.images.length > 0 && (
        <div className="mt-1.5 text-xs text-muted-foreground">
          {botLog.images.length} {t('bots.imagesAttached')}
        </div>
      )}
    </div>
  );
}
