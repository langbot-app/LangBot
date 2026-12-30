import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import {
  AlertTriangle,
  ArrowRight,
  ChevronDown,
  Clock3,
  Loader2,
  RefreshCw,
} from 'lucide-react';
import { useSidebarData } from '../components/home-sidebar/SidebarDataContext';
import { AssistantAction } from '../components/assistant/AssistantAction';
import { Button } from '@/components/ui/button';
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from '@/components/ui/sheet';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { backendClient } from '@/app/infra/http';
import { useScheduleResources } from './useScheduleResources';
import type {
  ScheduledTask,
  ScheduledTaskRun,
} from '@/app/infra/entities/schedule';
import {
  formatDateTime,
  relativeTime,
  runReason,
  scheduleDescription,
  serverDate,
  targetsForDisplay,
} from './helpers';
import { ActionTile, RunBadge, StateBadge } from './parts';
import TaskActions, { type TaskOperations } from './TaskActions';

const asRecord = (value: unknown) =>
  (value && typeof value === 'object' ? value : {}) as Record<string, any>;

function Detail({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[minmax(0,30%)_minmax(0,1fr)] gap-3 py-1.5 text-sm">
      <span className="text-muted-foreground wrap-anywhere">{label}</span>
      <span className="min-w-0 wrap-anywhere">{children}</span>
    </div>
  );
}

function targetText(
  target: Record<string, any> | undefined,
  t: (key: string) => string,
) {
  if (!target) return '—';
  const type = target.target_type || target.type;
  const id = target.target_id || target.id;
  const label =
    type === 'group'
      ? t('schedules.targetGroup')
      : type === 'person'
        ? t('schedules.targetPerson')
        : type;
  return `${label} ${id}`;
}

/** What the task does, in sentences, for the sheet and the editor. */
export function ActionSummary({
  task,
  resources,
}: {
  task: ScheduledTask;
  resources: ReturnType<typeof useScheduleResources>;
}) {
  const { t } = useTranslation();
  const { agents, bots } = resources;
  const { pipelines } = useSidebarData();
  // An unavailable catalog is different from a deleted reference.
  const named = (items: typeof bots | typeof agents, uuid?: string) => {
    if (!uuid) return '—';
    if (items === undefined) return '…';
    if (items === null) return t('common.loadFailedTitle');
    return (
      items.find((item) => item.uuid === uuid)?.name ||
      t('schedules.missingRef', { id: uuid.slice(0, 8) })
    );
  };
  const action = asRecord(task.action_spec);
  const botName = (uuid?: string) => named(bots, uuid);
  if (task.action_type === 'conversation') {
    const processor = asRecord(action.processor);
    return (
      <div className="grid">
        <Detail label={t('schedules.bot')}>{botName(action.bot_uuid)}</Detail>
        <Detail label={t('schedules.inChat')}>
          {targetText(action.target, t)}
        </Detail>
        <Detail label={t('schedules.handledBy')}>
          {processor.mode === 'agent' || processor.mode === 'pipeline'
            ? named(agents, processor.agent_uuid ?? processor.pipeline_uuid)
            : t('schedules.handledByRoute')}
        </Detail>
        <Detail label={t('schedules.prompt')}>
          <span className="block max-h-40 overflow-auto whitespace-pre-wrap">
            {action.instruction || '—'}
          </span>
        </Detail>
        {asRecord(action.reminder).user_request_excerpt && (
          <Detail label={t('schedules.userRequest')}>
            {asRecord(action.reminder).user_request_excerpt}
          </Detail>
        )}
        {asRecord(action.reminder).creator_id && (
          <Detail label={t('schedules.setBy')}>
            {asRecord(action.reminder).creator_id}
          </Detail>
        )}
        <Detail label={t('schedules.allowSkip')}>
          {action.allow_skip === false ? t('schedules.no') : t('schedules.yes')}
        </Detail>
      </div>
    );
  }
  if (task.action_type === 'agent') {
    const delivery = asRecord(action.response_delivery);
    return (
      <div className="grid">
        <Detail label={t('schedules.agent')}>
          {named(agents, action.agent_uuid)}
        </Detail>
        {task.can_edit_sandbox_group && action.sandbox_group && (
          <Detail label={t('schedules.sandboxGroup')}>
            {action.sandbox_group}
          </Detail>
        )}
        <Detail label={t('schedules.prompt')}>
          <span className="block max-h-40 overflow-auto whitespace-pre-wrap">
            {action.prompt_template || '—'}
          </span>
        </Detail>
        <Detail label={t('schedules.result')}>
          {delivery.mode === 'bot_target'
            ? t('schedules.resultSent', {
                bot: botName(delivery.bot_uuid),
                target: targetText(delivery.target, t),
                condition: t(
                  `schedules.conditions.${delivery.condition || 'always'}`,
                ),
              })
            : t('schedules.resultKept')}
        </Detail>
      </div>
    );
  }
  if (task.action_type === 'bot_message') {
    const chain = Array.isArray(action.message_chain)
      ? action.message_chain
      : [action.message_chain];
    return (
      <div className="grid">
        <Detail label={t('schedules.bot')}>{botName(action.bot_uuid)}</Detail>
        <Detail label={t('schedules.sendTo')}>
          {targetText(action.target, t)}
        </Detail>
        <Detail label={t('schedules.message')}>
          <span className="block max-h-40 overflow-auto whitespace-pre-wrap">
            {chain.map((item) => asRecord(item).text || '').join('') || '—'}
          </span>
        </Detail>
      </div>
    );
  }
  if (task.action_type === 'workflow') {
    const targets = (action.targets || []) as Array<Record<string, any>>;
    return (
      <div className="grid">
        <Detail label={t('schedules.actions.workflow')}>
          <Link
            className="text-(--lb-link) hover:underline"
            to={`/home/workflows?id=${action.workflow_uuid}`}
          >
            {pipelines.find((item) => item.id === action.workflow_uuid)?.name ||
              task.name}
          </Link>
        </Detail>
        {task.can_edit_sandbox_group && action.sandbox_group && (
          <Detail label={t('schedules.sandboxGroup')}>
            {action.sandbox_group}
          </Detail>
        )}
        {action.bot_uuid && (
          <Detail label={t('schedules.bot')}>{botName(action.bot_uuid)}</Detail>
        )}
        {targets.length > 0 && (
          <Detail label={t('schedules.sendTo')}>
            {targets.map((target) => targetText(target, t)).join(', ')}
          </Detail>
        )}
      </div>
    );
  }
  if (task.action_type === 'plugin_handler')
    return (
      <div className="grid">
        <Detail label={t('schedules.actions.plugin_handler')}>
          {task.owner_plugin_id || action.installation_uuid}
        </Detail>
        <Detail label={t('schedules.handler')}>{action.handler_key}</Detail>
      </div>
    );
  return (
    <div className="grid">
      <Detail label={t('schedules.actions.box_script')}>
        {action.language}
      </Detail>
      <Detail label={t('schedules.script')}>
        <pre className="max-h-32 overflow-auto rounded bg-muted p-2 text-xs">
          {action.script_body}
        </pre>
      </Detail>
    </div>
  );
}

function duration(run: ScheduledTaskRun): string | null {
  if (!run.started_at || !run.finished_at) return null;
  const ms =
    (serverDate(run.finished_at)?.valueOf() ?? 0) -
    (serverDate(run.started_at)?.valueOf() ?? 0);
  if (!Number.isFinite(ms) || ms < 0) return null;
  return ms < 1000
    ? `${ms} ms`
    : ms < 60000
      ? `${(ms / 1000).toFixed(1)} s`
      : `${Math.round(ms / 60000)} min`;
}

// Older runs may contain plain text or a truncated JSON summary.
function workflowReply(summary: string) {
  try {
    const result = JSON.parse(summary);
    if (
      (result?.execution_uuid || result?.workflow_uuid) &&
      Array.isArray(result.replies) &&
      result.replies.every((reply: unknown) => typeof reply === 'string')
    ) {
      return result.replies.join('\n\n').trim() as string;
    }
  } catch {
    // Fall back to displaying the stored summary verbatim.
  }
}

function RunItem({
  workflow,
  run,
  canManage,
  onCancel,
  onDiagnose,
  timezone,
}: {
  workflow: boolean;
  run: ScheduledTaskRun;
  canManage: boolean;
  onCancel: () => void;
  onDiagnose: () => void;
  timezone: string;
}) {
  const { t } = useTranslation();
  const targets = targetsForDisplay(run);
  const reason = runReason(run, t);
  const reply =
    workflow && run.result_summary ? workflowReply(run.result_summary) : null;
  const took = duration(run);
  const failed =
    ['failed', 'interrupted', 'misfired'].includes(run.status) ||
    targets.some((target) => target.status === 'failed');
  return (
    <li
      className="grid min-w-0 gap-2 text-sm wrap-anywhere py-4"
      data-testid="schedule-run"
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-medium tabular-nums">
          {formatDateTime(run.started_at || run.scheduled_for, timezone)}
        </span>
        <RunBadge status={run.status} />
        <span className="text-xs text-muted-foreground">
          {t(`schedules.sources.${run.trigger_source || 'schedule'}`, {
            defaultValue: run.trigger_source,
          })}
          {(run.attempt || 1) > 1 &&
            ` · ${t('schedules.attempt', { count: run.attempt })}`}
          {took && ` · ${took}`}
        </span>
        {run.status === 'running' && canManage && (
          <Button
            variant="outline"
            size="sm"
            className="ml-auto h-7"
            onClick={onCancel}
          >
            {t('schedules.cancel')}
          </Button>
        )}
      </div>
      {reason && <p className="text-sm text-muted-foreground">{reason}</p>}
      {run.result_summary && (
        <div className="rounded-(--lb-radius-button) bg-muted/70 p-3 text-sm">
          <p className="max-h-48 overflow-auto whitespace-pre-wrap">
            {reply || run.result_summary}
          </p>
          {reply && (
            <details className="mt-2">
              <summary className="cursor-pointer text-xs text-muted-foreground">
                {t('monitoring.unified.payload')}
              </summary>
              <pre className="mt-2 max-h-48 overflow-auto text-xs whitespace-pre-wrap">
                {run.result_summary}
              </pre>
            </details>
          )}
        </div>
      )}
      {targets.length > 0 && (
        <ul className="grid min-w-0 gap-2 rounded-(--lb-radius-button) bg-muted/70 p-3 text-sm">
          {targets.map((target) => (
            <li
              key={target.uuid || target.target_index}
              className="flex items-center justify-between gap-2"
            >
              <span className="min-w-0 wrap-anywhere">
                {[target.target_type, target.target_id]
                  .filter(Boolean)
                  .join(':') ||
                  (workflow ? t('schedules.actions.workflow') : '—')}
              </span>
              <RunBadge status={target.status || 'pending'} />
            </li>
          ))}
        </ul>
      )}
      {(failed || run.agent_run_id || run.monitoring_message_id) && (
        <div className="flex flex-wrap items-center gap-2">
          {failed && (
            <AssistantAction
              task="diagnose"
              beforeOpen={onDiagnose}
              reference={t('knowledgeTasks.runRef', {
                task: run.task_uuid,
                run: run.uuid,
              })}
              className="-ml-2"
            />
          )}
          {(run.agent_run_id || run.monitoring_message_id) && (
            <Link
              to="/home/monitoring"
              className="flex w-fit items-center gap-1 text-xs text-(--lb-link) hover:underline"
            >
              {t('schedules.openMonitoring')}
              <ArrowRight className="size-3" />
            </Link>
          )}
        </div>
      )}
    </li>
  );
}

export default function ScheduleSheet({
  task,
  open,
  onOpenChange,
  tab,
  onTabChange,
  canManage,
  operations,
  version,
}: {
  task: ScheduledTask | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  tab: 'overview' | 'runs';
  onTabChange: (tab: 'overview' | 'runs') => void;
  canManage: boolean;
  operations: TaskOperations;
  /** Bumped after any operation, so the run list reloads. */
  version: number;
}) {
  const { t, i18n } = useTranslation();
  const [result, setResult] = useState<{
    id: string;
    history: ScheduledTaskRun[];
  } | null>(null);
  const [upcoming, setUpcoming] = useState<string[]>([]);
  const uuid = task?.uuid;
  const runsTab = useRef<HTMLButtonElement>(null);
  const resources = useScheduleResources(open && tab === 'overview');
  const runs = result && result.id === uuid ? result.history : null;
  const [failure, setFailure] = useState<{
    id: string;
    message: string;
  } | null>(null);
  const runError = failure && failure.id === uuid ? failure.message : '';
  const [refresh, setRefresh] = useState(0);
  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    if (!open || tab !== 'runs' || !uuid) return;
    let ignore = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function loadRuns(id: string) {
      try {
        const response = await backendClient.getScheduleRuns(id);
        if (ignore) return;
        const history = response.runs || [];
        setFailure(null);
        setResult({ id, history });
        if (history.some((run) => run.status === 'running')) {
          timer = setTimeout(() => void loadRuns(id), 3000);
        }
      } catch (cause) {
        if (!ignore)
          setFailure({
            id,
            message:
              (cause as { msg?: string }).msg || t('schedules.loadRunsFailed'),
          });
      }
    }
    void loadRuns(uuid);
    return () => {
      ignore = true;
      clearTimeout(timer);
    };
  }, [open, tab, t, uuid, version, refresh]);

  useEffect(() => {
    if (!open || !task || task.status !== 'active' || tab !== 'overview') {
      setUpcoming([]);
      return;
    }
    let stale = false;
    backendClient
      .previewSchedule({
        schedule_type: task.schedule_type,
        cron_expression: task.cron_expression,
        interval_seconds: task.interval_seconds,
        run_at: task.run_at,
        timezone: task.timezone,
        count: 3,
      })
      .then((result) => {
        if (!stale) setUpcoming(result.next_runs || []);
      })
      .catch(() => {
        if (!stale) setUpcoming([]);
      });
    return () => {
      stale = true;
    };
  }, [open, task, tab]);

  const retry = (task?.retry_policy_json || {}) as { max_attempts?: number };

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent
        className="flex w-full flex-col gap-0 p-0 sm:max-w-xl"
        onOpenAutoFocus={(event) => {
          const heading = (
            event.currentTarget as HTMLElement
          ).querySelector<HTMLElement>('[data-slot=sheet-title]');
          if (heading) {
            event.preventDefault();
            heading.focus({ preventScroll: true });
          }
        }}
      >
        {task && (
          <>
            <SheetHeader className="px-5 pt-6 pb-3 [@media(max-height:420px)]:py-2">
              <div className="flex items-start gap-3 pe-7">
                <ActionTile type={task.action_type} />
                <div className="min-w-0 flex-1">
                  <SheetTitle
                    tabIndex={-1}
                    className="flex flex-wrap items-center gap-2 outline-none"
                  >
                    <span
                      className="line-clamp-2 text-xl font-semibold wrap-anywhere [@media(max-height:420px)]:line-clamp-1 [@media(max-height:420px)]:text-base"
                      title={task.name}
                    >
                      {task.name}
                    </span>
                    <StateBadge task={task} />
                  </SheetTitle>
                  <SheetDescription className="wrap-anywhere">
                    {scheduleDescription(task, t, task.timezone)} ·{' '}
                    {task.timezone}
                  </SheetDescription>
                </div>
              </div>
            </SheetHeader>

            <Tabs
              value={tab}
              onValueChange={(value) =>
                onTabChange(value as 'overview' | 'runs')
              }
              className="flex min-h-0 flex-1 flex-col gap-0"
            >
              <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/70 px-5 pt-1 pb-3 [@media(max-height:420px)]:py-1">
                <TabsList className="h-auto min-h-10 max-w-[calc(100%-2.5rem)]">
                  <TabsTrigger
                    className="min-h-8 flex-auto whitespace-normal wrap-anywhere"
                    value="overview"
                  >
                    {t('schedules.overview')}
                  </TabsTrigger>
                  <TabsTrigger
                    className="min-h-8 flex-auto whitespace-normal wrap-anywhere"
                    ref={runsTab}
                    value="runs"
                  >
                    {t('schedules.runs')}
                  </TabsTrigger>
                </TabsList>
                {tab === 'runs' && (
                  <Button
                    variant="ghost"
                    size="icon"
                    className="size-8"
                    onClick={reload}
                    aria-label={t('common.refresh')}
                  >
                    <RefreshCw className="size-4" />
                  </Button>
                )}
              </div>

              <TabsContent
                value="overview"
                className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-5 py-4"
              >
                <TaskActions
                  task={task}
                  canManage={canManage}
                  operations={operations}
                  variant="sheet"
                />
                {task.status === 'needs_rebind' && (
                  <Notice>{t('schedules.needsRebindHint')}</Notice>
                )}
                {task.circuit_state === 'open' && (
                  <Notice>
                    {t('schedules.circuitOpenHint', {
                      count: task.consecutive_failures || 0,
                      time: formatDateTime(task.circuit_open_until),
                    })}
                  </Notice>
                )}
                {task.description && (
                  <p className="mb-4 whitespace-pre-wrap wrap-anywhere text-sm text-muted-foreground">
                    {task.description}
                  </p>
                )}
                <section className="mb-6 grid gap-4 rounded-(--lb-radius-card) bg-muted p-4 sm:grid-cols-2">
                  <div className="min-w-0">
                    <p className="mb-2 flex items-center gap-1.5 text-sm text-muted-foreground">
                      <Clock3 className="size-4" />
                      {t('schedules.nextRun')}
                    </p>
                    {task.next_run_at && task.status === 'active' ? (
                      <>
                        <p className="text-lg font-semibold tabular-nums">
                          {relativeTime(task.next_run_at, i18n.language)}
                        </p>
                        <p className="text-sm text-muted-foreground tabular-nums">
                          {formatDateTime(task.next_run_at, task.timezone)}
                        </p>
                      </>
                    ) : (
                      '—'
                    )}
                  </div>
                  <button
                    type="button"
                    className="group min-w-0 cursor-pointer rounded-lg text-left focus-visible:outline-ring"
                    onClick={() => runsTab.current?.focus()}
                  >
                    <span className="mb-2 flex items-center gap-1.5 text-sm text-(--lb-link) group-hover:underline">
                      {t('schedules.lastRun')}
                      <ArrowRight className="size-4" />
                    </span>
                    {task.last_run_status && (
                      <RunBadge status={task.last_run_status} />
                    )}
                    {task.last_run_at ? (
                      <span className="mt-1 block text-sm tabular-nums text-muted-foreground">
                        {formatDateTime(task.last_run_at, task.timezone)}
                      </span>
                    ) : (
                      !task.last_run_status && (
                        <span className="text-sm">
                          {t('schedules.neverRan')}
                        </span>
                      )
                    )}
                  </button>
                  {upcoming.length > 1 && (
                    <details className="text-sm sm:col-span-2">
                      <summary className="cursor-pointer text-muted-foreground">
                        {t('schedules.preview')}
                      </summary>
                      <ul className="mt-2 space-y-1 tabular-nums">
                        {upcoming.map((value) => (
                          <li key={value}>
                            {formatDateTime(value, task.timezone)}
                          </li>
                        ))}
                      </ul>
                    </details>
                  )}
                </section>
                <Group title={t('schedules.sections.what')}>
                  <ActionSummary task={task} resources={resources} />
                </Group>
                <div className="pb-2">
                  <Detail label={t('schedules.owner')}>
                    {task.owner_type === 'workflow' ? (
                      <Link
                        className="text-(--lb-link) hover:underline"
                        to={`/home/workflows?id=${task.owner_ref}`}
                      >
                        {t('schedules.owners.workflow')}
                      </Link>
                    ) : task.owner_type === 'plugin' ? (
                      `${t('schedules.owners.plugin')} · ${task.owner_plugin_id || task.owner_ref}`
                    ) : task.owner_type === 'conversation' ? (
                      t('schedules.owners.conversation')
                    ) : (
                      t('schedules.owners.user')
                    )}
                  </Detail>
                  <details className="group mt-5">
                    <summary className="mb-2 flex cursor-pointer items-center justify-between text-sm font-semibold">
                      {t('schedules.sections.policy')}
                      <ChevronDown className="size-4 transition-transform group-open:rotate-180" />
                    </summary>
                    <Detail label={t('schedules.timeoutMinutes')}>
                      {Math.round((task.timeout_seconds || 300) / 60)}
                    </Detail>
                    <Detail label={t('schedules.retries')}>
                      {t(`schedules.retryOptions.${retry.max_attempts ?? 0}`, {
                        defaultValue: String(retry.max_attempts ?? 0),
                      })}
                    </Detail>
                    <Detail label={t('schedules.catchUp')}>
                      {task.misfire_policy === 'fire_once'
                        ? t('schedules.catchUpOn')
                        : t('schedules.catchUpOff')}
                    </Detail>
                  </details>
                </div>
              </TabsContent>

              <TabsContent
                value="runs"
                className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-5"
              >
                {runError && (
                  <div
                    role="alert"
                    className="mt-4 flex items-center justify-between gap-3 rounded-(--lb-radius-card) bg-muted p-4 text-sm wrap-anywhere"
                  >
                    {runError}
                    <Button variant="outline" size="sm" onClick={reload}>
                      {t('common.retry')}
                    </Button>
                  </div>
                )}
                {runs === null || (runError && !runs.length) ? (
                  !runError && (
                    <div className="flex justify-center py-12">
                      <Loader2 className="size-5 animate-spin text-muted-foreground" />
                    </div>
                  )
                ) : runs.length === 0 ? (
                  <p className="py-12 text-center text-sm text-muted-foreground">
                    {t('schedules.neverRan')}
                  </p>
                ) : (
                  <ul className="divide-y divide-border/70 pb-4">
                    {runs.map((run) => (
                      <RunItem
                        key={run.uuid}
                        workflow={task.action_type === 'workflow'}
                        timezone={task.timezone}
                        run={run}
                        canManage={canManage}
                        onCancel={() => void operations.cancelRun(task, run)}
                        onDiagnose={() => onOpenChange(false)}
                      />
                    ))}
                  </ul>
                )}
              </TabsContent>
            </Tabs>
          </>
        )}
      </SheetContent>
    </Sheet>
  );
}

function Group({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="mb-5">
      <h3 className="mb-2 text-sm font-semibold">{title}</h3>
      {children}
    </section>
  );
}

function Notice({ children }: { children: ReactNode }) {
  return (
    <div className="mb-4 flex gap-2 rounded-(--lb-radius-card) border border-amber-500/30 bg-amber-500/10 p-3 text-sm text-amber-800 dark:text-amber-300">
      <AlertTriangle className="mt-0.5 size-4 shrink-0" />
      <span>{children}</span>
    </div>
  );
}
