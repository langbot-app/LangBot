import { AssistantAction } from '../../components/assistant/AssistantAction';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronRight, RefreshCw } from 'lucide-react';
import AgentRunTimeline, { isReplyStep, isMockStep } from './AgentRunTimeline';
import { backendClient } from '@/app/infra/http';
import type {
  AgentPlatformTool,
  ProcessorRun,
  ProcessorRunEvent,
} from '@/app/infra/entities/api';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { eventPatternLabel } from '@/app/home/components/event-patterns/event-pattern-groups';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Alert, AlertDescription } from '@/components/ui/alert';
import LoadErrorState from '@/components/LoadErrorState';
import {
  Collapsible,
  CollapsibleTrigger,
  CollapsibleContent,
} from '@/components/ui/collapsible';
import { executionSteps } from './debug-execution';
import { ProcessorPayload } from './PluginProcessorTrace';
import {
  formatRunDuration,
  processorRunDuration,
} from './processor-run-timing';

import { uiLocale } from '@/i18n/locale';
const activeStatuses = new Set([
  'created',
  'pending',
  'queued',
  'claimed',
  'running',
  'waiting',
]);
const failedStatuses = new Set(['failed', 'timeout']);
const json = (value: unknown) =>
  typeof value === 'string' ? value : JSON.stringify(value, null, 2);
const textClass =
  'whitespace-pre-wrap break-words [overflow-wrap:anywhere] text-sm';

export default function AgentMonitoringTab({
  agentId,
  platformTools,
}: {
  agentId: string;
  platformTools: AgentPlatformTool[];
}) {
  const { t } = useTranslation();
  const [runs, setRuns] = useState<ProcessorRun[]>([]);
  const [total, setTotal] = useState<number>();
  const [cursor, setCursor] = useState<number | null>(null);
  const [selectedId, setSelectedId] = useState<string>();
  const [selected, setSelected] = useState<ProcessorRun>();
  const [events, setEvents] = useState<ProcessorRunEvent[]>([]);
  const [eventCursor, setEventCursor] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingTrace, setLoadingTrace] = useState(false);
  const [listError, setListError] = useState(false);
  const [traceError, setTraceError] = useState(false);
  const [paging, setPaging] = useState(false);
  const [traceRevision, setTraceRevision] = useState(0);
  const generation = useRef(0);
  const listBusy = useRef(false);
  const listInitialized = useRef(false);
  const traceBusy = useRef(false);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      generation.current += 1;
    };
  }, []);

  const refresh = useCallback(async () => {
    if (listBusy.current) return;
    listBusy.current = true;
    try {
      const page = await backendClient.getProcessorRuns(agentId);
      if (!alive.current) return;
      if (!Array.isArray(page.items)) {
        setListError(true);
        return;
      }
      setRuns((current) => {
        const merged = new Map(page.items.map((run) => [run.run_id, run]));
        current.forEach((run) => {
          if (!merged.has(run.run_id)) merged.set(run.run_id, run);
        });
        return [...merged.values()];
      });
      if (!listInitialized.current) {
        setCursor(page.has_more ? page.next_cursor : null);
        listInitialized.current = true;
      }
      setTotal(page.total);
      setSelectedId((current) => current ?? page.items[0]?.run_id);
      setListError(false);
    } catch {
      if (alive.current) setListError(true);
    } finally {
      listBusy.current = false;
      if (alive.current) setLoading(false);
    }
  }, [agentId]);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => {
      if (!document.hidden) void refresh();
    }, 5000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  useEffect(() => {
    if (!selectedId) return;
    const version = ++generation.current;
    setEvents([]);
    setSelected(undefined);
    setEventCursor(null);
    setLoadingTrace(true);
    setPaging(false);
    setTraceError(false);
    traceBusy.current = false;
    void backendClient
      .getProcessorRunEvents(agentId, selectedId)
      .then((page) => {
        if (generation.current !== version) return;
        setSelected(page.run);
        setEvents(page.items);
        setEventCursor(page.has_more ? page.next_cursor : null);
      })
      .catch(() => {
        if (generation.current === version) setTraceError(true);
      })
      .finally(() => {
        if (generation.current === version) setLoadingTrace(false);
      });
    return () => {
      generation.current += 1;
    };
  }, [agentId, selectedId, traceRevision]);

  const nextEvents = useCallback(async () => {
    if (!selectedId || traceBusy.current || loadingTrace) return;
    const version = generation.current;
    traceBusy.current = true;
    setPaging(true);
    try {
      const page = await backendClient.getProcessorRunEvents(
        agentId,
        selectedId,
        eventCursor ?? events.at(-1)?.sequence,
      );
      if (generation.current !== version) return;
      setSelected(page.run);
      setEvents((current) => [
        ...new Map(
          [...current, ...page.items].map((event) => [event.sequence, event]),
        ).values(),
      ]);
      setEventCursor(page.has_more ? page.next_cursor : null);
      setTraceError(false);
    } catch {
      if (generation.current === version) setTraceError(true);
    } finally {
      if (generation.current === version) {
        traceBusy.current = false;
        setPaging(false);
      }
    }
  }, [agentId, selectedId, eventCursor, events, loadingTrace]);

  useEffect(() => {
    if (
      !selected ||
      !activeStatuses.has(selected.status) ||
      eventCursor !== null
    )
      return;
    const timer = window.setInterval(() => {
      if (!document.hidden) void nextEvents();
    }, 3000);
    return () => window.clearInterval(timer);
  }, [selected, eventCursor, nextEvents]);

  async function moreRuns() {
    if (cursor === null || listBusy.current) return;
    listBusy.current = true;
    setLoading(true);
    try {
      const page = await backendClient.getProcessorRuns(agentId, cursor);
      if (!alive.current) return;
      setRuns((current) => [
        ...new Map(
          [...current, ...page.items].map((run) => [run.run_id, run]),
        ).values(),
      ]);
      setCursor(page.has_more ? page.next_cursor : null);
      setListError(false);
    } catch {
      if (alive.current) setListError(true);
    } finally {
      listBusy.current = false;
      if (alive.current) setLoading(false);
    }
  }

  const labels = Object.fromEntries(
    platformTools.map((tool) => [tool.name, extractI18nObject(tool.label)]),
  );
  const steps = executionSteps(events).filter(
    (step) => step.kind === 'tool' || step.text.trim() || step.reasoning.trim(),
  );
  const toolSteps = steps.filter((step) => step.kind === 'tool');
  const sentCount = toolSteps.filter(
    (step) =>
      isReplyStep(step) && !isMockStep(step) && step.status === 'completed',
  ).length;
  const sendFailed = toolSteps.some(
    (step) => isReplyStep(step) && step.status === 'failed',
  );
  const duration = selected ? processorRunDuration(selected) : null;
  const failureReason =
    selected?.status_reason ||
    events.findLast((event) => event.type === 'run.failed')?.data.error;
  const models = [
    ...new Set(
      events.flatMap((event) => {
        const message = event.data.message ?? event.data.chunk;
        return message &&
          typeof message === 'object' &&
          'model' in message &&
          typeof message.model === 'string' &&
          message.model
          ? [message.model]
          : [];
      }),
    ),
  ];
  const stateLabel = (run: ProcessorRun) =>
    run.status === 'queued' && run.status_reason === 'agent_concurrency_limit'
      ? t('agents.concurrencyQueued')
      : t(
          `agents.eventProcessor.status_${({ created: 'pending', claimed: 'queued' } as Record<string, string>)[run.status] ?? run.status}`,
          {
            defaultValue: run.status,
          },
        );
  const debugRun = (run: ProcessorRun) =>
    run.binding_id?.startsWith('debug:') || run.metadata.source === 'webui';

  return (
    <div
      className="flex flex-col gap-4 lg:min-h-0 lg:flex-1"
      data-testid="agent-monitoring"
    >
      <div className="flex shrink-0 items-center justify-between gap-3">
        <p className="text-sm text-muted-foreground @max-md/history:text-xs">
          {t('agents.monitoring.description')}
        </p>
        <Button
          variant="outline"
          size="sm"
          aria-label={t('monitoring.refreshData')}
          onClick={() => {
            void refresh();
            setTraceRevision((value) => value + 1);
          }}
        >
          <RefreshCw className="size-4" />
          <span className="@max-md/history:hidden">
            {t('monitoring.refreshData')}
          </span>
        </Button>
      </div>
      {listError && (
        <LoadErrorState
          compact
          title={t('monitoring.loadError')}
          onRetry={refresh}
        />
      )}
      <div className="grid gap-5 @3xl/history:min-h-0 @3xl/history:flex-1 @3xl/history:grid-cols-[minmax(15rem,0.8fr)_minmax(0,2fr)]">
        <section
          className="flex min-w-0 flex-col gap-2 lg:min-h-0"
          aria-label={t('agents.eventProcessor.runs')}
        >
          <p className="text-sm font-medium">
            {t('agents.eventProcessor.runs')}
            {total !== undefined && (
              <span className="ml-2 text-muted-foreground">{total}</span>
            )}
          </p>
          <div className="max-h-64 min-h-0 space-y-1 overflow-y-auto rounded-(--lb-radius-card) bg-muted p-1.5 @3xl/history:max-h-none @3xl/history:flex-1">
            {runs.map((run) => (
              <Button
                key={run.run_id}
                variant="ghost"
                aria-pressed={selectedId === run.run_id}
                onClick={() => setSelectedId(run.run_id)}
                className="h-auto w-full flex-col items-stretch gap-2 rounded-(--lb-radius-button) px-3 py-3 text-left font-normal hover:bg-card aria-pressed:bg-card aria-pressed:text-(--lb-link) aria-pressed:shadow-xs"
              >
                <span className="flex items-center justify-between gap-2">
                  <span className="truncate font-medium">
                    {eventPatternLabel(run.metadata.event_type ?? '', t)}
                  </span>
                  <Badge
                    status={run.status}
                    variant={
                      failedStatuses.has(run.status) ? 'destructive' : 'outline'
                    }
                  >
                    {stateLabel(run)}
                  </Badge>
                </span>
                {run.metadata.input?.text && (
                  <span className="truncate text-sm">
                    {run.metadata.input.text}
                  </span>
                )}
                <span className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
                  <time>
                    {new Date(run.created_at * 1000).toLocaleString(uiLocale())}
                  </time>
                  {debugRun(run) && (
                    <Badge status="debug">{t('agents.debugTab')}</Badge>
                  )}
                  {processorRunDuration(run) !== null && (
                    <span>{formatRunDuration(processorRunDuration(run)!)}</span>
                  )}
                </span>
              </Button>
            ))}
            {!runs.length && (
              <p className="p-4 text-sm text-muted-foreground">
                {loading ? t('common.loading') : t('agents.monitoring.empty')}
              </p>
            )}
            {cursor !== null && (
              <Button
                variant="ghost"
                className="w-full"
                disabled={loading}
                onClick={() => void moreRuns()}
              >
                {t('agents.eventProcessor.loadMore')}
              </Button>
            )}
          </div>
        </section>
        <section
          aria-label={t('agents.monitoring.execution')}
          className="min-w-0 space-y-4 @3xl/history:min-h-0 @3xl/history:overflow-y-auto @3xl/history:pr-2"
        >
          {loadingTrace ? (
            <p role="status">{t('common.loading')}</p>
          ) : (
            selected && (
              <>
                <div className="space-y-2 pb-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="font-medium wrap-anywhere">
                      {eventPatternLabel(selected.metadata.event_type ?? '', t)}
                    </h2>
                    <Badge
                      status={selected.status}
                      variant={
                        failedStatuses.has(selected.status)
                          ? 'destructive'
                          : 'outline'
                      }
                    >
                      {stateLabel(selected)}
                    </Badge>
                    {(failedStatuses.has(selected.status) || sendFailed) && (
                      <AssistantAction
                        task="diagnose"
                        reference={selected.run_id}
                        className="ml-auto"
                      />
                    )}
                    {debugRun(selected) && (
                      <Badge status="debug">{t('agents.debugTab')}</Badge>
                    )}
                  </div>
                  <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
                    <time>
                      {new Date(selected.created_at * 1000).toLocaleString(
                        uiLocale(),
                      )}
                    </time>
                    {duration !== null && (
                      <span>
                        {t('monitoring.llmCalls.duration')}:{' '}
                        {formatRunDuration(duration)}
                      </span>
                    )}
                    {models.length > 0 && (
                      <span className="wrap-anywhere">{models.join(', ')}</span>
                    )}
                    {selected.usage?.total_tokens != null && (
                      <span>
                        {t('monitoring.llmCalls.totalTokens')}:{' '}
                        {selected.usage.total_tokens.toLocaleString(uiLocale())}
                      </span>
                    )}
                  </div>
                </div>
                <div className="grid grid-cols-3 gap-2 rounded-(--lb-radius-card) bg-muted wrap-anywhere [&>div]:min-w-0 @max-md/history:[&>div]:p-2">
                  <div className="space-y-1 p-4">
                    <p className="text-xs text-muted-foreground">
                      {t('agents.monitoring.runStatus')}
                    </p>
                    <p className="text-sm font-semibold">
                      {stateLabel(selected)}
                    </p>
                  </div>
                  <div className="space-y-1 p-4">
                    <p className="text-xs text-muted-foreground">
                      {t('agents.monitoring.toolCalls')}
                    </p>
                    <p className="text-sm font-semibold tabular-nums">
                      {toolSteps.length}
                    </p>
                  </div>
                  <div className="space-y-1 p-4">
                    <p className="text-xs text-muted-foreground">
                      {t('agents.monitoring.delivery')}
                    </p>
                    <p
                      className={`text-sm font-semibold ${sendFailed ? 'text-destructive' : ''}`}
                    >
                      {t(
                        `agents.monitoring.${sendFailed ? 'sendFailed' : sentCount ? 'sendCount' : 'noSend'}`,
                        { count: sentCount },
                      )}
                    </p>
                  </div>
                </div>
                {selected.metadata.runner_diagnostics && (
                  <ProcessorPayload
                    title={t('agents.monitoring.runnerDiagnostics', {
                      runner: selected.runner_id,
                      missing: Object.values(
                        selected.metadata.runner_diagnostics.unavailable,
                      ).reduce((sum, count) => sum + count, 0),
                    })}
                    value={selected.metadata.runner_diagnostics}
                  />
                )}
                {failedStatuses.has(selected.status) && failureReason && (
                  <Alert variant="destructive">
                    <AlertDescription className={textClass}>
                      {json(failureReason)}
                    </AlertDescription>
                  </Alert>
                )}
                <Card className="gap-2 rounded-none bg-transparent py-2">
                  <CardHeader className="px-1">
                    <CardTitle className="text-sm">
                      {t('agents.monitoring.input')}
                    </CardTitle>
                  </CardHeader>
                  <CardContent className="space-y-2 px-1">
                    {selected.metadata.input?.text && (
                      <p className={textClass}>
                        {selected.metadata.input.text}
                      </p>
                    )}
                    {(selected.metadata.input ??
                      selected.metadata.input_event) != null ? (
                      <ProcessorPayload
                        title={t('agents.monitoring.eventData')}
                        value={
                          selected.metadata.input_event
                            ? {
                                ...selected.metadata.input,
                                event: selected.metadata.input_event,
                              }
                            : selected.metadata.input
                        }
                      />
                    ) : (
                      <p className="text-sm text-muted-foreground">
                        {t('agents.monitoring.inputUnavailable')}
                      </p>
                    )}
                  </CardContent>
                </Card>
                <h3 className="text-sm font-medium">
                  {t('agents.monitoring.execution')}
                  <span className="ml-2 text-muted-foreground">
                    {steps.length}
                  </span>
                </h3>
                {!steps.length && (
                  <p className="px-1 py-4 text-sm text-muted-foreground">
                    {t('agents.monitoring.noSteps')}
                  </p>
                )}
                <AgentRunTimeline
                  steps={steps}
                  labels={labels}
                  active={
                    activeStatuses.has(selected.status) || eventCursor !== null
                  }
                />
                {events
                  .filter((event) => event.type === 'processor.log')
                  .map((event) => (
                    <Alert
                      key={event.sequence}
                      variant={
                        event.data.level === 'error' ? 'destructive' : 'default'
                      }
                    >
                      <AlertDescription className={textClass}>
                        {String(event.data.text ?? '')}
                      </AlertDescription>
                    </Alert>
                  ))}
                {eventCursor !== null && (
                  <Button
                    variant="outline"
                    disabled={paging}
                    onClick={() => void nextEvents()}
                  >
                    {t('agents.eventProcessor.loadMore')}
                  </Button>
                )}
                <Collapsible>
                  <CollapsibleTrigger asChild>
                    <Button variant="ghost" className="group">
                      <ChevronRight className="size-4 group-data-[state=open]:rotate-90" />
                      {t('agents.monitoring.rawEvents')}
                    </Button>
                  </CollapsibleTrigger>
                  <CollapsibleContent>
                    <pre
                      className={`${textClass} rounded-md bg-muted p-3 font-mono text-xs`}
                    >
                      {json({
                        run_id: selected.run_id,
                        runner_id: selected.runner_id,
                        usage: selected.usage,
                        events,
                      })}
                    </pre>
                  </CollapsibleContent>
                </Collapsible>
              </>
            )
          )}
          {traceError && (
            <LoadErrorState
              title={t('monitoring.loadError')}
              onRetry={() => setTraceRevision((value) => value + 1)}
            />
          )}
        </section>
      </div>
    </div>
  );
}
