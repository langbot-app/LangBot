import { useCallback, useEffect, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { AlertTriangle, ExternalLink, Loader2, RefreshCw } from 'lucide-react';
import { toast } from 'sonner';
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
import type { Agent, Bot } from '@/app/infra/entities/api';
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

/** Names for the bots and Agents a task refers to, loaded once per sheet. */
function useNames() {
  const [agents, setAgents] = useState<Record<string, Agent>>({});
  const [bots, setBots] = useState<Record<string, Bot>>({});
  const [loaded, setLoaded] = useState(false);
  useEffect(() => {
    let cancelled = false;
    Promise.all([backendClient.getAgents(), backendClient.getBots()])
      .then(([agentResponse, botResponse]) => {
        if (cancelled) return;
        setAgents(
          Object.fromEntries(
            (agentResponse.agents || []).map((agent) => [agent.uuid, agent]),
          ),
        );
        setBots(
          Object.fromEntries(
            (botResponse.bots || []).map((bot) => [bot.uuid, bot]),
          ),
        );
        setLoaded(true);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);
  return { agents, bots, loaded };
}

function Detail({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[6.5rem_1fr] gap-3 py-1.5 text-sm">
      <span className="text-muted-foreground">{label}</span>
      <span className="min-w-0 break-words">{children}</span>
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
export function ActionSummary({ task }: { task: ScheduledTask }) {
  const { t } = useTranslation();
  const { agents, bots, loaded } = useNames();
  // A reference that no longer resolves is named as such, not shown as an id.
  const named = (name: string | undefined, uuid?: string) =>
    name ||
    (uuid
      ? loaded
        ? t('schedules.missingRef', { id: uuid.slice(0, 8) })
        : '…'
      : '—');
  const action = asRecord(task.action_spec);
  const botName = (uuid?: string) => named(uuid && bots[uuid]?.name, uuid);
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
            ? named(
                agents[processor.agent_uuid ?? processor.pipeline_uuid]?.name,
                processor.agent_uuid ?? processor.pipeline_uuid,
              )
            : t('schedules.handledByRoute')}
        </Detail>
        <Detail label={t('schedules.prompt')}>
          <span className="line-clamp-4 whitespace-pre-wrap">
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
          {named(agents[action.agent_uuid]?.name, action.agent_uuid)}
        </Detail>
        {task.can_edit_sandbox_group && action.sandbox_group && (
          <Detail label={t('schedules.sandboxGroup')}>
            {action.sandbox_group}
          </Detail>
        )}
        <Detail label={t('schedules.prompt')}>
          <span className="line-clamp-4 whitespace-pre-wrap">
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
          <span className="line-clamp-4 whitespace-pre-wrap">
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
            className="text-blue-600 hover:underline dark:text-blue-400"
            to={`/home/workflows?id=${action.workflow_uuid}`}
          >
            {task.name}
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
        <Detail label={t('schedules.sendTo')}>
          {targets.length
            ? targets.map((target) => targetText(target, t)).join(', ')
            : '—'}
        </Detail>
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

function RunItem({
  run,
  canManage,
  onCancel,
}: {
  run: ScheduledTaskRun;
  canManage: boolean;
  onCancel: () => void;
}) {
  const { t } = useTranslation();
  const targets = targetsForDisplay(run);
  const reason = runReason(run, t);
  const took = duration(run);
  return (
    <li className="grid gap-2 py-3" data-testid="schedule-run">
      <div className="flex flex-wrap items-center gap-2">
        <RunBadge status={run.status} />
        <span className="text-sm tabular-nums">
          {formatDateTime(run.started_at || run.scheduled_for)}
        </span>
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
      {reason && <p className="text-xs text-muted-foreground">{reason}</p>}
      {run.result_summary && (
        <p className="line-clamp-3 whitespace-pre-wrap rounded-md bg-muted/50 p-2 text-xs">
          {run.result_summary}
        </p>
      )}
      {targets.length > 0 && (
        <ul className="grid gap-1 rounded-md border p-2 text-xs">
          {targets.map((target) => (
            <li
              key={target.uuid || target.target_index}
              className="flex items-center justify-between gap-2"
            >
              <span className="truncate">
                {target.target_type}:{target.target_id}
              </span>
              <RunBadge status={target.status || 'pending'} />
            </li>
          ))}
        </ul>
      )}
      {(run.agent_run_id || run.monitoring_message_id) && (
        <Link
          to="/home/monitoring"
          className="flex w-fit items-center gap-1 text-xs text-blue-600 hover:underline dark:text-blue-400"
        >
          <ExternalLink className="size-3" />
          {t('schedules.openMonitoring')}
        </Link>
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
  const [runs, setRuns] = useState<ScheduledTaskRun[] | null>(null);
  const [upcoming, setUpcoming] = useState<string[]>([]);
  const uuid = task?.uuid;

  const loadRuns = useCallback(async () => {
    if (!uuid) return;
    try {
      const response = await backendClient.getScheduleRuns(uuid);
      setRuns(response.runs || []);
    } catch (cause) {
      toast.error(
        (cause as { msg?: string }).msg || t('schedules.loadRunsFailed'),
      );
    }
  }, [t, uuid]);

  useEffect(() => {
    setRuns(null);
  }, [uuid]);

  useEffect(() => {
    if (!open || tab !== 'runs') return;
    void loadRuns();
  }, [loadRuns, open, tab, version]);

  // Follow runs that are still going.
  const running = runs?.some((run) => run.status === 'running');
  useEffect(() => {
    if (!open || tab !== 'runs' || !running) return;
    const timer = window.setInterval(() => void loadRuns(), 3000);
    return () => window.clearInterval(timer);
  }, [loadRuns, open, running, tab]);

  useEffect(() => {
    if (!open || !task || task.status !== 'active') {
      setUpcoming([]);
      return;
    }
    backendClient
      .previewSchedule({
        schedule_type: task.schedule_type,
        cron_expression: task.cron_expression,
        interval_seconds: task.interval_seconds,
        run_at: task.run_at,
        timezone: task.timezone,
        count: 3,
      })
      .then((result) => setUpcoming(result.next_runs || []))
      .catch(() => setUpcoming([]));
  }, [open, task]);

  const retry = (task?.retry_policy_json || {}) as { max_attempts?: number };

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent className="flex w-full flex-col gap-0 p-0 sm:max-w-xl">
        {task && (
          <>
            <SheetHeader className="border-b p-5 pr-12">
              <div className="flex items-start gap-3">
                <ActionTile type={task.action_type} />
                <div className="min-w-0 flex-1">
                  <SheetTitle className="flex flex-wrap items-center gap-2">
                    <span className="truncate">{task.name}</span>
                    <StateBadge task={task} />
                  </SheetTitle>
                  <SheetDescription>
                    {scheduleDescription(task, t)} · {task.timezone}
                  </SheetDescription>
                </div>
              </div>
              <TaskActions
                task={task}
                canManage={canManage}
                operations={operations}
                variant="sheet"
              />
            </SheetHeader>

            <Tabs
              value={tab}
              onValueChange={(value) =>
                onTabChange(value as 'overview' | 'runs')
              }
              className="flex min-h-0 flex-1 flex-col gap-0"
            >
              <div className="flex items-center justify-between border-b px-5 py-2">
                <TabsList>
                  <TabsTrigger value="overview">
                    {t('schedules.overview')}
                  </TabsTrigger>
                  <TabsTrigger value="runs">{t('schedules.runs')}</TabsTrigger>
                </TabsList>
                {tab === 'runs' && (
                  <Button
                    variant="ghost"
                    size="icon"
                    className="size-8"
                    onClick={() => void loadRuns()}
                    aria-label={t('common.refresh')}
                  >
                    <RefreshCw className="size-4" />
                  </Button>
                )}
              </div>

              <TabsContent
                value="overview"
                className="min-h-0 flex-1 overflow-y-auto px-5 py-4"
              >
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
                  <p className="mb-4 whitespace-pre-wrap text-sm text-muted-foreground">
                    {task.description}
                  </p>
                )}
                <Group title={t('schedules.sections.when')}>
                  <Detail label={t('schedules.schedule')}>
                    {scheduleDescription(task, t)}
                  </Detail>
                  <Detail label={t('schedules.timezone')}>
                    {task.timezone}
                  </Detail>
                  <Detail label={t('schedules.nextRun')}>
                    {task.next_run_at && task.status === 'active' ? (
                      <>
                        {formatDateTime(task.next_run_at)}
                        <span className="text-muted-foreground">
                          {' '}
                          · {relativeTime(task.next_run_at, i18n.language)}
                        </span>
                      </>
                    ) : (
                      '—'
                    )}
                  </Detail>
                  {upcoming.length > 1 && (
                    <Detail label={t('schedules.thenAt')}>
                      <span className="tabular-nums">
                        {upcoming
                          .slice(1)
                          .map((value) => formatDateTime(value))
                          .join(' · ')}
                      </span>
                    </Detail>
                  )}
                  <Detail label={t('schedules.lastRun')}>
                    {task.last_run_at ? (
                      <span className="flex flex-wrap items-center gap-2">
                        {formatDateTime(task.last_run_at)}
                        {task.last_run_status && (
                          <RunBadge status={task.last_run_status} />
                        )}
                      </span>
                    ) : (
                      t('schedules.neverRan')
                    )}
                  </Detail>
                </Group>
                <Group title={t('schedules.sections.what')}>
                  <ActionSummary task={task} />
                </Group>
                <Group title={t('schedules.sections.policy')}>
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
                  <Detail label={t('schedules.owner')}>
                    {task.owner_type === 'workflow' ? (
                      <Link
                        className="text-blue-600 hover:underline dark:text-blue-400"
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
                </Group>
              </TabsContent>

              <TabsContent
                value="runs"
                className="min-h-0 flex-1 overflow-y-auto px-5"
              >
                {runs === null ? (
                  <div className="flex justify-center py-12">
                    <Loader2 className="size-5 animate-spin text-muted-foreground" />
                  </div>
                ) : runs.length === 0 ? (
                  <p className="py-12 text-center text-sm text-muted-foreground">
                    {t('schedules.noRuns')}
                  </p>
                ) : (
                  <ul className="divide-y">
                    {runs.map((run) => (
                      <RunItem
                        key={run.uuid}
                        run={run}
                        canManage={canManage}
                        onCancel={() => void operations.cancelRun(task, run)}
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
      <h3 className="mb-1 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        {title}
      </h3>
      <div className="divide-y divide-border/60">{children}</div>
    </section>
  );
}

function Notice({ children }: { children: ReactNode }) {
  return (
    <div className="mb-4 flex gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-sm text-amber-800 dark:text-amber-300">
      <AlertTriangle className="mt-0.5 size-4 shrink-0" />
      <span>{children}</span>
    </div>
  );
}
