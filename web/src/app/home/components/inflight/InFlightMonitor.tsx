import { useEffect, useRef, useState } from 'react';
import { LoaderCircle } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import type { InflightSnapshot } from '@/app/infra/entities/api/monitoring-executions';
import { Button } from '@/components/ui/button';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import ExecutionDetailSheet, {
  type ExecutionSelection,
} from '@/app/home/monitoring/components/executions/ExecutionDetailSheet';
import { executionStatusLabel } from '@/app/home/monitoring/components/executions/ExecutionTable';
import styles from './inflight.module.css';
import ExecutionNodes from './ExecutionNodes';
import DockIcon from './DockIcon';

type Row = InflightSnapshot['items'][number] & { settledAt?: number };
const keyOf = (row: Row) => `${row.source}:${row.id}`;
const active = (row: Row) => ['running', 'queued'].includes(row.status_group);

function stage(row: Row): string {
  if (!active(row)) return row.status_group;
  if (row.status_group === 'queued') return 'queued';
  const event = row.progress_event || '';
  if (event.startsWith('interaction.')) return 'waiting';
  if (event.startsWith('tool.') && !event.endsWith('completed')) return 'tool';
  if (event.includes('reasoning')) return 'thinking';
  if (event === 'message.completed') return 'replying';
  if (event.startsWith('message.')) return 'generating';
  return 'running';
}

function WorkspaceMonitor() {
  const { t } = useTranslation();
  const [rows, setRows] = useState<Row[]>([]);
  const [open, setOpen] = useState(false);
  const [connected, setConnected] = useState(true);
  const [total, setTotal] = useState(0);
  const [truncated, setTruncated] = useState(false);
  const [selected, setSelected] = useState<ExecutionSelection | null>(null);
  const [now, setNow] = useState(Date.now());
  const known = useRef(new Map<string, Row>());
  useEffect(() => {
    let disposed = false;
    let first = true;
    let controller: AbortController | undefined;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    const seen = new Set<string>();
    const accept = (snapshot: InflightSnapshot) => {
      const time = Date.now();
      const present = new Set(snapshot.items.map(keyOf));
      // A reconnect is a fresh authoritative snapshot. Do not leave vanished
      // executions spinning forever or infer successful completion from absence.
      if (!snapshot.truncated) {
        for (const [key, row] of known.current) {
          if (active(row) && !present.has(key)) known.current.delete(key);
        }
      }
      for (const row of snapshot.items) {
        const key = keyOf(row);
        const previous = known.current.get(key);
        if (active(row) || previous || (!first && !seen.has(key))) {
          known.current.set(key, {
            ...row,
            settledAt: active(row) ? undefined : (previous?.settledAt ?? time),
          });
        }
        seen.add(key);
      }
      // Retain terminal results briefly, including runs completed between frames.
      for (const [key, row] of known.current) {
        if (row.settledAt && time - row.settledAt > 8000)
          known.current.delete(key);
      }
      while (seen.size > 2000) seen.delete(seen.values().next().value!);
      while (known.current.size > 200)
        known.current.delete(known.current.keys().next().value!);
      first = false;
      setRows([...known.current.values()]);
      setTotal(snapshot.active_total);
      setTruncated(snapshot.truncated);
    };
    const connect = async () => {
      if (disposed || document.hidden) return;
      controller = new AbortController();
      const connection = controller;
      try {
        await backendClient.streamInflight((frame) => {
          if (disposed || connection.signal.aborted) return;
          failures = 0;
          if (frame.kind !== 'heartbeat')
            setConnected(frame.kind !== 'unavailable');
          if (frame.kind === 'snapshot') accept(frame.data);
        }, connection.signal);
      } catch {
        if (!disposed && !connection.signal.aborted) {
          setConnected(false);
          failures += 1;
        }
      }
      if (!disposed && !connection.signal.aborted && !document.hidden) {
        retry = setTimeout(
          connect,
          Math.min(30000, 1000 * 2 ** failures) + Math.random() * 500,
        );
      }
    };
    const visibility = () => {
      clearTimeout(retry);
      controller?.abort();
      if (!document.hidden) retry = setTimeout(connect, 100);
    };
    void connect();
    document.addEventListener('visibilitychange', visibility);
    const tick = setInterval(() => {
      const time = Date.now();
      let changed = false;
      for (const [key, row] of known.current) {
        if (row.settledAt && time - row.settledAt > 8000) {
          known.current.delete(key);
          changed = true;
        }
      }
      if (changed) setRows([...known.current.values()]);
      if (known.current.size) setNow(time);
    }, 1000);
    return () => {
      disposed = true;
      controller?.abort();
      clearTimeout(retry);
      clearInterval(tick);
      document.removeEventListener('visibilitychange', visibility);
    };
  }, []);

  const ordered = [...rows].sort(
    (a, b) =>
      Number(active(b)) - Number(active(a)) ||
      (b.created_at_ms ?? 0) - (a.created_at_ms ?? 0),
  );
  const latest = ordered.find(active);
  const eventName = (row: Row) =>
    row.source === 'workflow'
      ? row.target_name || t('workflows.title')
      : t(
          `bots.eventNames.${(row.event_type || row.title).replaceAll('.', '_')}`,
          {
            defaultValue: row.event_type || row.title,
          },
        );
  const stageName = (row: Row) =>
    t(`inflight.${stage(row)}`, { defaultValue: executionStatusLabel(row, t) });
  return (
    <>
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <Button
            variant="ghost"
            size="sm"
            className="h-7 min-w-0 gap-1.5 px-2 text-xs font-normal text-muted-foreground data-[state=open]:bg-accent"
            aria-label={`${t('inflight.title')}: ${total}`}
          >
            <span
              className={`shrink-0 ${!connected ? 'text-amber-600' : total > 0 ? 'text-[#2288ee]' : ''}`}
            >
              {connected && total > 0 ? (
                <LoaderCircle className="size-3.5 animate-spin motion-reduce:animate-none" />
              ) : (
                <DockIcon kind="activity" />
              )}
            </span>
            <span className={total > 0 ? 'text-foreground' : ''}>
              {t('inflight.title')}
            </span>
            <span className="font-mono tabular-nums">{total}</span>
            {latest && (
              <span className="hidden min-w-0 truncate md:inline">
                · {eventName(latest)} · {stageName(latest)}
              </span>
            )}
          </Button>
        </PopoverTrigger>
        <PopoverContent
          side="top"
          align="start"
          sideOffset={8}
          collisionPadding={8}
          className="w-[min(340px,calc(100vw-16px))] overflow-hidden p-0"
          aria-label={t('inflight.title')}
        >
          <p className="px-3 py-2 text-xs font-medium">
            {t('inflight.title')}{' '}
            <span className="font-mono text-muted-foreground">{total}</span>
          </p>
          {!connected && (
            <p
              className="border-t px-4 py-2 text-xs text-amber-600"
              role="status"
            >
              {t('inflight.reconnecting')}
            </p>
          )}
          <div className="max-h-[min(420px,55dvh)] overflow-y-auto border-t">
            {rows.length === 0 && connected && (
              <div
                className="flex flex-col items-center gap-2 px-4 py-8 text-muted-foreground"
                role="status"
              >
                <DockIcon kind="completed" />
                <p className="text-xs">{t('inflight.empty')}</p>
              </div>
            )}
            {ordered.slice(0, 20).map((row) => {
              const phase = stage(row);
              const label = stageName(row);
              const elapsed = Math.max(
                0,
                Math.floor(
                  ((row.finished_at_ms ?? row.settledAt ?? now) -
                    (row.started_at_ms ?? row.created_at_ms ?? now)) /
                    1000,
                ),
              );
              const processorUrl = !row.target_id
                ? null
                : row.target_kind === 'workflow'
                  ? `/home/workflows?id=${encodeURIComponent(row.target_id)}&tab=logs&run=${encodeURIComponent(row.id)}`
                  : [
                        'pipeline',
                        'agent',
                        'processor',
                        'event_processor',
                      ].includes(row.target_kind)
                    ? `/home/${row.target_kind === 'pipeline' ? 'pipelines' : 'agents'}?id=${encodeURIComponent(row.target_id)}&tab=logs`
                    : null;
              const leaving = !!row.settledAt && now - row.settledAt >= 7000;
              return (
                <div
                  key={keyOf(row)}
                  className={`${styles.task} ${leaving ? styles.leaving : ''} border-b px-3 py-2 last:border-b-0`}
                >
                  <div className="flex items-center gap-2">
                    <span
                      className={
                        row.has_error ? 'text-destructive' : 'text-primary'
                      }
                      title={label}
                      role="img"
                      aria-label={label}
                    >
                      <DockIcon kind={active(row) ? 'event' : phase} />
                    </span>
                    <button
                      type="button"
                      onClick={() => setSelected(row)}
                      className="min-w-0 flex-1 truncate rounded py-1 text-left text-xs hover:underline focus-visible:ring-2 focus-visible:ring-ring"
                      title={`${t('inflight.details')}: ${row.input_preview || row.event_type || row.title}`}
                      aria-label={`${t('inflight.details')}: ${row.event_type || row.title}`}
                    >
                      {eventName(row)}
                    </button>
                    <span className="shrink-0 font-mono text-[10px] tabular-nums text-muted-foreground">
                      {elapsed}s
                    </span>
                  </div>
                  <ExecutionNodes
                    row={row}
                    processorUrl={processorUrl}
                    running={active(row) && connected}
                  />
                  <div
                    className="mt-1.5 h-1 overflow-hidden rounded-full bg-muted"
                    role="progressbar"
                    aria-label={label}
                    {...(!active(row)
                      ? {
                          'aria-valuenow': 100,
                          'aria-valuemin': 0,
                          'aria-valuemax': 100,
                        }
                      : {})}
                  >
                    <div
                      className={`h-full rounded-full ${row.has_error ? 'bg-destructive' : 'bg-primary'} ${active(row) && connected ? styles.active : 'w-full'}`}
                    />
                  </div>
                </div>
              );
            })}
          </div>
          {(truncated || rows.length > 20) && (
            <p className="border-t px-4 py-2 text-xs text-muted-foreground">
              {t('inflight.limited')}
            </p>
          )}
        </PopoverContent>
      </Popover>
      <ExecutionDetailSheet
        row={selected}
        onSelect={setSelected}
        onClose={() => setSelected(null)}
      />
    </>
  );
}

export default function InFlightMonitor() {
  const workspace = useCurrentWorkspace();
  if (!workspace?.permissions.includes('resource.view')) return null;
  return <WorkspaceMonitor key={workspace.workspace.uuid} />;
}
