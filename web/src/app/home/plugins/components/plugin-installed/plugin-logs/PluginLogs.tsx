import { useCallback, useEffect, useRef, useState } from 'react';
import { httpClient } from '@/app/infra/http/HttpClient';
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
import { RefreshCw, ScrollText } from 'lucide-react';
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

function LogRow({ entry }: { entry: PluginLogEntry }) {
  const parsed = parseLine(entry.text);
  const style = levelStyle(entry.level);
  const error = isErrorLevel(entry.level);

  return (
    <div
      title={entry.text}
      className={cn(
        'grid grid-cols-[auto_minmax(0,1fr)] gap-x-2 px-3 hover:bg-muted/60 sm:grid-cols-[4.25rem_3rem_minmax(0,1fr)] sm:gap-x-3',
        parsed.head ? 'pt-1.5 pb-0.5' : 'py-0',
        error && 'bg-red-500/[0.04] hover:bg-red-500/[0.08]',
      )}
    >
      <span
        className={cn(
          'select-none tabular-nums text-muted-foreground/70',
          !parsed.head && 'hidden sm:inline',
        )}
      >
        {parsed.head ? formatTime(entry.ts) : ''}
      </span>
      <span
        className={cn(
          'select-none font-semibold',
          style.className,
          !parsed.head && 'hidden sm:inline',
        )}
      >
        {parsed.head ? style.label : ''}
      </span>
      <span
        className={cn(
          'col-span-2 whitespace-pre-wrap break-words sm:col-span-1',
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
          <span className="ml-2 inline-block select-none whitespace-nowrap text-[0.7rem] text-muted-foreground/60">
            {parsed.location}
          </span>
        )}
      </span>
    </div>
  );
}

export default function PluginLogs({
  pluginAuthor,
  pluginName,
}: {
  pluginAuthor: string;
  pluginName: string;
}) {
  const { t } = useTranslation();
  const [logs, setLogs] = useState<PluginLogEntry[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [level, setLevel] = useState<string>('ALL');
  const [autoRefresh, setAutoRefresh] = useState(true);
  const scrollRef = useRef<HTMLDivElement>(null);
  const atBottomRef = useRef(true);

  const fetchLogs = useCallback(() => {
    setIsLoading(true);
    httpClient
      .getPluginLogs(
        pluginAuthor,
        pluginName,
        500,
        level === 'ALL' ? undefined : level,
      )
      .then((res) => {
        setLogs(res.logs ?? []);
      })
      .catch(() => {
        setLogs([]);
      })
      .finally(() => {
        setIsLoading(false);
      });
  }, [pluginAuthor, pluginName, level]);

  useEffect(() => {
    fetchLogs();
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
    <div className="flex h-full flex-col gap-3">
      <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-2">
        <Select value={level} onValueChange={setLevel}>
          <SelectTrigger size="sm" className="w-[120px]">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {LEVEL_OPTIONS.map((opt) => (
              <SelectItem key={opt} value={opt}>
                {opt === 'ALL' ? t('plugins.logsLevelAll') : opt}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <span className="text-xs tabular-nums text-muted-foreground">
          {t('plugins.logsCount', { count: logs.length })}
        </span>
        <div className="ml-auto flex items-center gap-3">
          <div className="flex items-center gap-2">
            <Switch
              id="plugin-logs-auto-refresh"
              checked={autoRefresh}
              onCheckedChange={setAutoRefresh}
            />
            <Label
              htmlFor="plugin-logs-auto-refresh"
              className="cursor-pointer text-sm font-normal text-muted-foreground"
            >
              {t('plugins.logsAutoRefresh')}
            </Label>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-8"
            onClick={fetchLogs}
            disabled={isLoading}
            title={t('plugins.logsRefresh')}
            aria-label={t('plugins.logsRefresh')}
          >
            <RefreshCw className={cn('size-4', isLoading && 'animate-spin')} />
          </Button>
        </div>
      </div>

      <div
        ref={scrollRef}
        onScroll={handleScroll}
        className="min-h-[320px] max-h-[70vh] flex-1 overflow-auto overscroll-none rounded-(--lb-radius-card) border border-border bg-muted/60 py-1.5 font-mono text-xs leading-5 md:max-h-none"
      >
        {logs.length === 0 ? (
          <div className="flex h-full min-h-[300px] flex-col items-center justify-center gap-2 px-6 text-center text-sm text-muted-foreground">
            <ScrollText className="size-6 opacity-60" />
            <span className="max-w-sm font-sans">{t('plugins.logsEmpty')}</span>
          </div>
        ) : (
          logs.map((entry, idx) => (
            <LogRow key={`${entry.ts}-${idx}`} entry={entry} />
          ))
        )}
      </div>
    </div>
  );
}
