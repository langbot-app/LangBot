import { useCallback, useEffect, useRef, useState } from 'react';
import { CircleAlert, Loader2, RefreshCw, ScrollText } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { PluginLogEntry } from '@/app/infra/entities/plugin';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { cn } from '@/lib/utils';

const LEVEL_OPTIONS = ['ALL', 'DEBUG', 'INFO', 'WARNING', 'ERROR'] as const;

// SDK process logging line, e.g.
// [2026-12-06 16:46:14.310598+00:00] INFO  [PLUGIN.a/b.CLI] mount (controller.py:199) [1][MainThread/-][ws=-][-] Mounting plugin
const SDK_LINE_RE =
  /^\[[^\]]+\] [A-Z]+ +\[[^\]]+\] \S+ \(([^()]+?:\d+)\) \[\d+\]\[[^\]]*\]\[ws=[^\]]*\]\[[^\]]*\] ?([\s\S]*)$/;
// Legacy SDK line, e.g. [06-13 10:30:00.123] main.py (45) - [INFO] : message
const LEGACY_LINE_RE = /^\[[^\]]+\] (\S+) \((\d+)\) - \[[A-Z]+\] : ?([\s\S]*)$/;

interface ParsedLine {
  /** False for continuation lines (tracebacks, multi-line messages). */
  head: boolean;
  message: string;
  location?: string;
}

function parseLine(text: string): ParsedLine {
  const sdk = SDK_LINE_RE.exec(text);
  if (sdk) {
    return { head: true, message: sdk[2], location: sdk[1] };
  }
  const legacy = LEGACY_LINE_RE.exec(text);
  if (legacy) {
    return {
      head: true,
      message: legacy[3],
      location: `${legacy[1]}:${legacy[2]}`,
    };
  }
  return { head: false, message: text };
}

function formatTime(ts: number): string {
  const d = new Date(ts * 1000);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

const LEVEL_STYLES: Record<string, { label: string; className: string }> = {
  DEBUG: { label: 'DEBUG', className: 'text-muted-foreground' },
  INFO: { label: 'INFO', className: 'text-sky-600 dark:text-sky-400' },
  WARNING: { label: 'WARN', className: 'text-amber-600 dark:text-amber-400' },
  ERROR: { label: 'ERROR', className: 'text-red-600 dark:text-red-400' },
  CRITICAL: { label: 'CRIT', className: 'text-red-600 dark:text-red-400' },
};

function levelStyle(level: string) {
  return LEVEL_STYLES[level] ?? LEVEL_STYLES.INFO;
}

function isErrorLevel(level: string) {
  return level === 'ERROR' || level === 'CRITICAL';
}

function LogRow({ entry, plain }: { entry: PluginLogEntry; plain: boolean }) {
  const parsed: ParsedLine = plain
    ? { head: true, message: entry.text }
    : parseLine(entry.text);
  const style = levelStyle(entry.level);
  const error = isErrorLevel(entry.level);

  return (
    <div
      title={entry.text}
      className={cn(
        'grid grid-cols-[auto_minmax(0,1fr)] gap-x-2 px-3 hover:bg-muted/60 @md:grid-cols-[4.25rem_3rem_minmax(0,1fr)] @md:gap-x-3',
        parsed.head ? 'pt-1.5 pb-0.5' : 'py-0',
        error && 'bg-red-500/[0.04] hover:bg-red-500/[0.08]',
      )}
    >
      <span
        className={cn(
          'select-none tabular-nums text-muted-foreground/70',
          !parsed.head && 'hidden @md:inline',
        )}
      >
        {parsed.head ? formatTime(entry.ts) : ''}
      </span>
      <span
        className={cn(
          'select-none font-semibold',
          style.className,
          !parsed.head && 'hidden @md:inline',
        )}
      >
        {parsed.head ? style.label : ''}
      </span>
      <span
        className={cn(
          'col-span-2 min-w-0 whitespace-pre-wrap wrap-anywhere @md:col-span-1',
          error
            ? 'text-red-700 dark:text-red-300'
            : entry.level === 'DEBUG'
              ? 'text-muted-foreground'
              : 'text-foreground/90',
          !parsed.head && 'text-muted-foreground',
        )}
      >
        {parsed.message}
        {parsed.location && (
          <span className="ml-2 select-none text-[0.7rem] text-muted-foreground">
            {parsed.location}
          </span>
        )}
      </span>
    </div>
  );
}

export default function ExtensionLogs({
  load,
  source,
}: {
  load: (level?: string) => Promise<{ logs: PluginLogEntry[] }>;
  source: 'plugins' | 'mcp';
}) {
  const { t } = useTranslation();
  const [logs, setLogs] = useState<PluginLogEntry[] | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [failed, setFailed] = useState(false);
  const [level, setLevel] = useState<string>('ALL');
  const [autoRefresh, setAutoRefresh] = useState(true);
  const scrollRef = useRef<HTMLDivElement>(null);
  const atBottomRef = useRef(true);
  const inFlight = useRef(false);
  const revision = useRef(0);
  const fetchLogs = useCallback(async () => {
    if (inFlight.current) return;
    const request = revision.current;
    inFlight.current = true;
    setIsLoading(true);
    try {
      const res = await load(level === 'ALL' ? undefined : level);
      if (request !== revision.current) return;
      setLogs(res.logs ?? []);
      setFailed(false);
    } catch {
      // Keep the last snapshot during a transient refresh failure.
      if (request === revision.current) setFailed(true);
    } finally {
      if (request === revision.current) {
        inFlight.current = false;
        setIsLoading(false);
      }
    }
  }, [load, level]);

  useEffect(() => {
    const generation = ++revision.current;
    atBottomRef.current = true;
    setLogs(null);
    setFailed(false);
    void fetchLogs();
    return () => {
      revision.current = generation + 1;
      inFlight.current = false;
    };
  }, [fetchLogs]);
  // Auto-refresh poll loop.
  useEffect(() => {
    if (!autoRefresh) return;
    const timer = setInterval(fetchLogs, 3000);
    return () => clearInterval(timer);
  }, [autoRefresh, fetchLogs]);

  // Keep view pinned to bottom when the user is already at the bottom.
  useEffect(() => {
    const el = scrollRef.current;
    if (el && atBottomRef.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [logs]);

  function handleScroll() {
    const el = scrollRef.current;
    if (!el) return;
    atBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
  }

  return (
    <div className="@container flex h-full min-w-0 flex-col gap-3">
      <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-2">
        <Select value={level} onValueChange={setLevel}>
          <SelectTrigger
            size="sm"
            aria-label={t(`${source}.logsLevelAll`)}
            className="min-w-28 w-auto max-w-full"
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {LEVEL_OPTIONS.map((opt) => (
              <SelectItem key={opt} value={opt}>
                {opt === 'ALL' ? t(`${source}.logsLevelAll`) : opt}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <span className="text-xs tabular-nums text-muted-foreground">
          {logs && t('plugins.logsCount', { count: logs.length })}
        </span>
        <div className="ml-auto flex items-center gap-3">
          <div className="flex items-center gap-2">
            <Switch
              id={`${source}-logs-auto-refresh`}
              checked={autoRefresh}
              onCheckedChange={setAutoRefresh}
            />
            <Label
              htmlFor={`${source}-logs-auto-refresh`}
              className="cursor-pointer text-sm font-normal text-muted-foreground"
            >
              {t(`${source}.logsAutoRefresh`)}
            </Label>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-8"
            onClick={fetchLogs}
            disabled={isLoading}
            title={t(`${source}.logsRefresh`)}
            aria-label={t(`${source}.logsRefresh`)}
          >
            <RefreshCw className={cn('size-4', isLoading && 'animate-spin')} />
          </Button>
        </div>
      </div>

      {failed && (
        <div
          role="alert"
          className="flex flex-wrap items-center gap-2 rounded-xl bg-amber-500/10 px-3 py-2 text-sm text-amber-800 dark:text-amber-300"
        >
          <CircleAlert className="size-4 shrink-0" aria-hidden />
          <span className="min-w-0 flex-1">{t('common.loadFailedTitle')}</span>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={isLoading}
            onClick={fetchLogs}
          >
            {t('common.retry')}
          </Button>
        </div>
      )}
      {(!failed || !!logs?.length) && (
        <div
          ref={scrollRef}
          onScroll={handleScroll}
          aria-busy={isLoading}
          className="min-h-0 flex-1 overflow-auto overscroll-contain rounded-(--lb-radius-card) border border-border bg-muted/50 py-1.5 font-mono text-xs leading-5"
        >
          {!logs?.length ? (
            <div
              role="status"
              className="flex h-full min-h-36 flex-col items-center justify-center gap-3 px-6 text-center font-sans text-sm text-muted-foreground"
            >
              {logs === null ? (
                <Loader2 className="size-5 animate-spin" />
              ) : (
                <ScrollText className="size-6" />
              )}
              <span className="max-w-sm">
                {logs === null ? t('common.loading') : t(`${source}.logsEmpty`)}
              </span>
              {logs && level !== 'ALL' && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => setLevel('ALL')}
                >
                  {t(`${source}.logsLevelAll`)}
                </Button>
              )}
            </div>
          ) : (
            logs.map((entry, idx) => (
              <LogRow
                key={`${entry.ts}-${idx}`}
                entry={entry}
                plain={source === 'mcp'}
              />
            ))
          )}
        </div>
      )}
    </div>
  );
}
