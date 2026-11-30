import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import {
  AlertTriangle,
  CalendarClock,
  ChevronRight,
  Circle,
  Clock3,
  ExternalLink,
  Loader2,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Trash2,
  X,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { ScrollArea } from '@/components/ui/scroll-area';
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from '@/components/ui/sheet';
import { Textarea } from '@/components/ui/textarea';
import { toast } from 'sonner';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import type { Agent, Bot } from '@/app/infra/entities/api';
import type {
  ScheduleActionType,
  ScheduleOwnerType,
  ScheduleStatus,
  ScheduledTask,
  ScheduledTaskRun,
  ScheduleType,
} from '@/app/infra/entities/schedule';
import {
  previewForDisplay,
  recentRunsForDisplay,
  scheduleDescription,
  targetsForDisplay,
} from './helpers';

type Draft = {
  name: string;
  description: string;
  schedule_type: ScheduleType;
  cron_expression: string;
  interval_seconds: string;
  run_at: string;
  timezone: string;
  action_type: 'agent' | 'bot_message';
  agent_uuid: string;
  prompt_template: string;
  conversation_mode: 'isolated' | 'target_session';
  delivery_mode: 'none' | 'bot_target';
  delivery_condition: 'always' | 'on_failure' | 'on_non_empty';
  bot_uuid: string;
  target_type: string;
  target_id: string;
  message: string;
};

const emptyDraft: Draft = {
  name: '',
  description: '',
  schedule_type: 'cron',
  cron_expression: '0 9 * * 1-5',
  interval_seconds: '3600',
  run_at: '',
  timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
  action_type: 'agent',
  agent_uuid: '',
  prompt_template: '',
  conversation_mode: 'isolated',
  delivery_mode: 'none',
  delivery_condition: 'always',
  bot_uuid: '',
  target_type: 'group',
  target_id: '',
  message: '',
};

const statusValues: Array<ScheduleStatus | 'all'> = [
  'all',
  'active',
  'paused',
  'completed',
  'needs_rebind',
  'archived',
];
const actionValues: Array<ScheduleActionType | 'all'> = [
  'all',
  'agent',
  'bot_message',
  'plugin_handler',
  'workflow',
  'box_script',
];

function formatDate(value?: string | null): string {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleString();
}

function statusClass(status: string): string {
  if (status === 'completed') return 'text-emerald-500';
  if (status === 'failed' || status === 'interrupted') return 'text-red-500';
  if (status === 'running') return 'text-blue-500';
  return 'text-muted-foreground';
}

function asDraft(task?: ScheduledTask | null): Draft {
  if (!task) return emptyDraft;
  const action = task.action_spec as Record<string, any>;
  const delivery = action.response_delivery || {};
  const target = action.target || delivery.target || {};
  return {
    ...emptyDraft,
    name: task.name,
    description: task.description || '',
    schedule_type: task.schedule_type,
    cron_expression: task.cron_expression || '',
    interval_seconds: String(task.interval_seconds || 3600),
    run_at: task.run_at ? task.run_at.slice(0, 16) : '',
    timezone: task.timezone || 'UTC',
    action_type: task.action_type === 'bot_message' ? 'bot_message' : 'agent',
    agent_uuid: action.agent_uuid || '',
    prompt_template: action.prompt_template || '',
    conversation_mode: action.conversation_mode || 'isolated',
    delivery_mode: delivery.mode || 'none',
    delivery_condition: delivery.condition || 'always',
    bot_uuid: action.bot_uuid || delivery.bot_uuid || '',
    target_type: target.target_type || 'group',
    target_id: target.target_id || '',
    message: Array.isArray(action.message_chain)
      ? action.message_chain.map((item) => item.text || '').join('')
      : action.message_chain?.text || '',
  };
}

function toPayload(draft: Draft): Record<string, unknown> {
  const schedule: Record<string, unknown> = {
    name: draft.name.trim(),
    description: draft.description,
    owner_type: 'user',
    schedule_type: draft.schedule_type,
    timezone: draft.timezone,
  };
  if (draft.schedule_type === 'cron')
    schedule.cron_expression = draft.cron_expression;
  if (draft.schedule_type === 'interval')
    schedule.interval_seconds = Number(draft.interval_seconds);
  if (draft.schedule_type === 'once' && draft.run_at) {
    const runAt = new Date(draft.run_at);
    if (!Number.isNaN(runAt.valueOf())) schedule.run_at = runAt.toISOString();
  }
  if (draft.action_type === 'agent') {
    schedule.action_type = 'agent';
    schedule.action_spec = {
      type: 'agent',
      agent_uuid: draft.agent_uuid,
      prompt_template: draft.prompt_template,
      conversation_mode: draft.conversation_mode,
      response_delivery: {
        mode: draft.delivery_mode,
        condition: draft.delivery_condition,
        ...(draft.delivery_mode === 'bot_target'
          ? {
              bot_uuid: draft.bot_uuid,
              target: {
                target_type: draft.target_type,
                target_id: draft.target_id,
              },
            }
          : {}),
      },
    };
  } else {
    schedule.action_type = 'bot_message';
    schedule.action_spec = {
      type: 'bot_message',
      bot_uuid: draft.bot_uuid,
      target: { target_type: draft.target_type, target_id: draft.target_id },
      message_chain: [{ type: 'text', text: draft.message }],
    };
  }
  return schedule;
}

export default function SchedulesPage() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const workspace = useCurrentWorkspace();
  const canView = workspace?.permissions.includes('resource.view') ?? false;
  const canManage = workspace?.permissions.includes('resource.manage') ?? false;
  const [tasks, setTasks] = useState<ScheduledTask[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<ScheduleStatus | 'all'>('all');
  const [ownerType, setOwnerType] = useState<ScheduleOwnerType | 'all'>('all');
  const [actionType, setActionType] = useState<ScheduleActionType | 'all'>(
    'all',
  );
  const [includeArchived, setIncludeArchived] = useState(false);
  const [query, setQuery] = useState('');
  const [selected, setSelected] = useState<ScheduledTask | null>(null);
  const [runs, setRuns] = useState<ScheduledTaskRun[]>([]);
  const [runsOpen, setRunsOpen] = useState(false);
  const [editorOpen, setEditorOpen] = useState(false);
  const [editing, setEditing] = useState<ScheduledTask | null>(null);
  const [draft, setDraft] = useState<Draft>(emptyDraft);
  const [preview, setPreview] = useState<string[]>([]);
  const [previewWarning, setPreviewWarning] = useState<string | null>(null);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [bots, setBots] = useState<Bot[]>([]);
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    if (!canView) return;
    setLoading(true);
    setError(null);
    try {
      const result = await backendClient.getSchedules({
        status: status === 'all' ? undefined : status,
        owner_type: ownerType === 'all' ? undefined : ownerType,
        action_type: actionType === 'all' ? undefined : actionType,
        include_archived: includeArchived,
      });
      setTasks(result.schedules || []);
    } catch (cause) {
      setError((cause as { msg?: string }).msg || t('schedules.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [actionType, canView, includeArchived, ownerType, status, t]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (!editorOpen) return;
    let cancelled = false;
    Promise.all([backendClient.getAgents(), backendClient.getBots()])
      .then(([agentResponse, botResponse]) => {
        if (cancelled) return;
        setAgents(agentResponse.agents || []);
        setBots(botResponse.bots || []);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [editorOpen]);

  useEffect(() => {
    if (!editorOpen || !draft.schedule_type) return;
    const timer = window.setTimeout(() => {
      const runAt = draft.run_at ? new Date(draft.run_at) : null;
      backendClient
        .previewSchedule({
          schedule_type: draft.schedule_type,
          cron_expression: draft.cron_expression,
          interval_seconds: Number(draft.interval_seconds),
          run_at:
            draft.schedule_type === 'once' &&
            runAt &&
            !Number.isNaN(runAt.valueOf())
              ? runAt.toISOString()
              : undefined,
          timezone: draft.timezone,
          count: 3,
        })
        .then((result) => {
          const display = previewForDisplay(result);
          setPreview(display.nextRuns);
          setPreviewWarning(display.warning);
        })
        .catch(() => {
          setPreview([]);
          setPreviewWarning(null);
        });
    }, 400);
    return () => window.clearTimeout(timer);
  }, [
    draft.cron_expression,
    draft.interval_seconds,
    draft.run_at,
    draft.schedule_type,
    draft.timezone,
    editorOpen,
  ]);

  const visibleTasks = useMemo(
    () =>
      tasks.filter((task) =>
        task.name.toLowerCase().includes(query.trim().toLowerCase()),
      ),
    [query, tasks],
  );

  if (!canView) {
    return (
      <div className="p-6 text-sm text-muted-foreground">
        {t('schedules.noPermission')}
      </div>
    );
  }

  async function mutate(action: () => Promise<unknown>, message: string) {
    try {
      await action();
      toast.success(message);
      await load();
      if (selected)
        setSelected((await backendClient.getSchedule(selected.uuid)) || null);
    } catch (cause) {
      toast.error(
        (cause as { msg?: string }).msg || t('schedules.operationFailed'),
      );
    }
  }

  function openCreate() {
    setEditing(null);
    setDraft(emptyDraft);
    setPreview([]);
    setPreviewWarning(null);
    setEditorOpen(true);
  }

  function openEdit(task: ScheduledTask) {
    setEditing(task);
    setDraft(asDraft(task));
    setEditorOpen(true);
  }

  async function saveDraft() {
    if (!draft.name.trim()) return toast.error(t('schedules.nameRequired'));
    setSaving(true);
    try {
      const payload = toPayload(draft);
      if (editing) await backendClient.updateSchedule(editing.uuid, payload);
      else await backendClient.createSchedule(payload);
      toast.success(editing ? t('schedules.updated') : t('schedules.created'));
      setEditorOpen(false);
      await load();
    } catch (cause) {
      toast.error(
        (cause as { msg?: string }).msg || t('schedules.operationFailed'),
      );
    } finally {
      setSaving(false);
    }
  }

  async function openRuns(task: ScheduledTask) {
    setSelected(task);
    setRunsOpen(true);
    try {
      const response = await backendClient.getScheduleRuns(task.uuid);
      setRuns(response.runs || []);
    } catch (cause) {
      toast.error(
        (cause as { msg?: string }).msg || t('schedules.loadRunsFailed'),
      );
    }
  }

  async function resume(task: ScheduledTask) {
    let runAt: string | undefined;
    if (
      task.schedule_type === 'once' &&
      task.run_at &&
      new Date(task.run_at) <= new Date()
    ) {
      const value = window.prompt(t('schedules.newRunAtPrompt'));
      if (!value) return;
      const parsed = new Date(value);
      if (Number.isNaN(parsed.valueOf()) || parsed <= new Date()) {
        toast.error(t('schedules.invalidRunAt'));
        return;
      }
      runAt = parsed.toISOString();
    }
    await mutate(
      () => backendClient.resumeSchedule(task.uuid, runAt),
      t('schedules.resumed'),
    );
  }

  async function remove(task: ScheduledTask) {
    if (!window.confirm(t('schedules.deleteConfirm'))) return;
    await mutate(
      () => backendClient.deleteSchedule(task.uuid),
      t('schedules.deleted'),
    );
    if (selected?.uuid === task.uuid) setSelected(null);
  }

  function setField<K extends keyof Draft>(key: K, value: Draft[K]) {
    setDraft((current) => ({ ...current, [key]: value }));
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-4 p-4 md:p-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-xl font-semibold">
            <CalendarClock className="size-5" />
            {t('schedules.title')}
          </h1>
          <p className="text-sm text-muted-foreground">
            {t('schedules.description')}
          </p>
        </div>
        <div className="flex gap-2">
          <Button
            variant="outline"
            size="icon"
            onClick={() => void load()}
            aria-label={t('common.refresh')}
          >
            <RefreshCw className="size-4" />
          </Button>
          {canManage && (
            <Button onClick={openCreate}>
              <Plus className="mr-2 size-4" />
              {t('schedules.create')}
            </Button>
          )}
        </div>
      </div>

      <Card>
        <CardContent className="flex flex-wrap items-end gap-3 p-4">
          <div className="min-w-44 flex-1">
            <Label htmlFor="schedule-search">{t('common.search')}</Label>
            <Input
              id="schedule-search"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder={t('schedules.searchPlaceholder')}
            />
          </div>
          <Filter
            label={t('schedules.status')}
            value={status}
            onChange={(value) => setStatus(value as ScheduleStatus | 'all')}
            options={statusValues.map((value) => [
              value,
              t(`schedules.statuses.${value}`),
            ])}
          />
          <Filter
            label={t('schedules.owner')}
            value={ownerType}
            onChange={(value) =>
              setOwnerType(value as ScheduleOwnerType | 'all')
            }
            options={[
              ['all', t('schedules.all')],
              ['user', t('schedules.owners.user')],
              ['plugin', t('schedules.owners.plugin')],
              ['workflow', t('schedules.owners.workflow')],
            ]}
          />
          <Filter
            label={t('schedules.action')}
            value={actionType}
            onChange={(value) =>
              setActionType(value as ScheduleActionType | 'all')
            }
            options={actionValues.map((value) => [
              value,
              t(`schedules.actions.${value}`),
            ])}
          />
          <label className="flex h-9 items-center gap-2 rounded-md border px-3 text-sm">
            <input
              type="checkbox"
              checked={includeArchived}
              onChange={(event) => setIncludeArchived(event.target.checked)}
            />
            {t('schedules.includeArchived')}
          </label>
        </CardContent>
      </Card>

      {error && (
        <Card>
          <CardContent className="flex items-center gap-2 p-4 text-sm text-destructive">
            <AlertTriangle className="size-4" />
            {error}
          </CardContent>
        </Card>
      )}
      {loading ? (
        <Card>
          <CardContent className="flex items-center justify-center p-12">
            <Loader2 className="size-5 animate-spin" />
          </CardContent>
        </Card>
      ) : visibleTasks.length === 0 ? (
        <Card>
          <CardContent className="p-12 text-center text-sm text-muted-foreground">
            {t('schedules.empty')}
          </CardContent>
        </Card>
      ) : (
        <Card className="min-h-0 flex-1 overflow-hidden">
          <ScrollArea className="h-full">
            <div className="divide-y">
              {visibleTasks.map((task) => (
                <ScheduleRow
                  key={task.uuid}
                  task={task}
                  canManage={canManage}
                  onSelect={() => setSelected(task)}
                  onRuns={() => void openRuns(task)}
                  onEdit={() => openEdit(task)}
                  onPause={() =>
                    void mutate(
                      () => backendClient.pauseSchedule(task.uuid),
                      t('schedules.paused'),
                    )
                  }
                  onResume={() => void resume(task)}
                  onTrigger={() =>
                    void mutate(
                      () => backendClient.triggerSchedule(task.uuid),
                      t('schedules.triggered'),
                    )
                  }
                  onArchive={() =>
                    void mutate(
                      () => backendClient.archiveSchedule(task.uuid),
                      t('schedules.archived'),
                    )
                  }
                  onDelete={() => void remove(task)}
                  t={t}
                />
              ))}
            </div>
          </ScrollArea>
        </Card>
      )}

      {selected && !runsOpen && (
        <TaskDetails
          task={selected}
          canManage={canManage}
          onRuns={() => void openRuns(selected)}
          onClose={() => setSelected(null)}
          navigate={navigate}
          t={t}
        />
      )}

      <Sheet open={runsOpen} onOpenChange={setRunsOpen}>
        <SheetContent className="w-full sm:max-w-2xl">
          <SheetHeader>
            <SheetTitle>
              {selected?.name} · {t('schedules.runs')}
            </SheetTitle>
            <SheetDescription>
              {t('schedules.runsDescription')}
            </SheetDescription>
          </SheetHeader>
          <ScrollArea className="mt-6 h-[calc(100vh-8rem)] pr-4">
            {runs.length === 0 ? (
              <p className="text-sm text-muted-foreground">
                {t('schedules.noRuns')}
              </p>
            ) : (
              <div className="space-y-3">
                {runs.map((run) => (
                  <RunCard
                    key={run.uuid}
                    run={run}
                    canManage={canManage}
                    onCancel={() =>
                      selected &&
                      void mutate(
                        () =>
                          backendClient.cancelScheduleRun(
                            selected.uuid,
                            run.uuid,
                          ),
                        t('schedules.cancelled'),
                      )
                    }
                    navigate={navigate}
                    t={t}
                  />
                ))}
              </div>
            )}
          </ScrollArea>
        </SheetContent>
      </Sheet>

      <Dialog open={editorOpen} onOpenChange={setEditorOpen}>
        <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-3xl">
          <DialogHeader>
            <DialogTitle>
              {editing ? t('schedules.edit') : t('schedules.create')}
            </DialogTitle>
            <DialogDescription>
              {t('schedules.editorDescription')}
            </DialogDescription>
          </DialogHeader>
          <div className="grid gap-4 py-2">
            <div className="grid gap-2">
              <Label>{t('common.name')}</Label>
              <Input
                value={draft.name}
                onChange={(event) => setField('name', event.target.value)}
              />
            </div>
            <div className="grid gap-2">
              <Label>{t('common.description')}</Label>
              <Textarea
                value={draft.description}
                onChange={(event) =>
                  setField('description', event.target.value)
                }
              />
            </div>
            <div className="grid gap-3 md:grid-cols-3">
              <div className="grid gap-2">
                <Label>{t('schedules.scheduleType')}</Label>
                <select
                  className="h-9 rounded-md border bg-background px-3 text-sm"
                  value={draft.schedule_type}
                  disabled={editing?.owner_type === 'workflow'}
                  onChange={(event) =>
                    setField(
                      'schedule_type',
                      event.target.value as ScheduleType,
                    )
                  }
                >
                  <option value="cron">Cron</option>
                  <option value="interval">{t('schedules.interval')}</option>
                  <option value="once">{t('schedules.once')}</option>
                </select>
              </div>
              <div className="grid gap-2">
                <Label>{t('schedules.timezone')}</Label>
                <Input
                  value={draft.timezone}
                  disabled={editing?.owner_type === 'workflow'}
                  onChange={(event) => setField('timezone', event.target.value)}
                />
              </div>
              <div className="grid gap-2">
                <Label>{t('schedules.presets')}</Label>
                <select
                  className="h-9 rounded-md border bg-background px-3 text-sm"
                  disabled={editing?.owner_type === 'workflow'}
                  defaultValue="custom"
                  onChange={(event) => {
                    const value = event.target.value;
                    if (value === 'hourly')
                      setDraft((current) => ({
                        ...current,
                        schedule_type: 'cron',
                        cron_expression: '0 * * * *',
                      }));
                    if (value === 'daily')
                      setDraft((current) => ({
                        ...current,
                        schedule_type: 'cron',
                        cron_expression: '0 9 * * *',
                      }));
                    if (value === 'weekday')
                      setDraft((current) => ({
                        ...current,
                        schedule_type: 'cron',
                        cron_expression: '0 9 * * 1-5',
                      }));
                  }}
                >
                  <option value="custom">{t('schedules.custom')}</option>
                  <option value="hourly">{t('schedules.presetHourly')}</option>
                  <option value="daily">{t('schedules.presetDaily')}</option>
                  <option value="weekday">
                    {t('schedules.presetWeekday')}
                  </option>
                </select>
              </div>
            </div>
            {draft.schedule_type === 'cron' && (
              <div className="grid gap-2">
                <Label>{t('schedules.cron')}</Label>
                <Input
                  value={draft.cron_expression}
                  disabled={editing?.owner_type === 'workflow'}
                  onChange={(event) =>
                    setField('cron_expression', event.target.value)
                  }
                />
              </div>
            )}
            {draft.schedule_type === 'interval' && (
              <div className="grid gap-2">
                <Label>{t('schedules.intervalSeconds')}</Label>
                <Input
                  type="number"
                  min="60"
                  value={draft.interval_seconds}
                  disabled={editing?.owner_type === 'workflow'}
                  onChange={(event) =>
                    setField('interval_seconds', event.target.value)
                  }
                />
              </div>
            )}
            {draft.schedule_type === 'once' && (
              <div className="grid gap-2">
                <Label>{t('schedules.runAt')}</Label>
                <Input
                  type="datetime-local"
                  value={draft.run_at}
                  disabled={editing?.owner_type === 'workflow'}
                  onChange={(event) => setField('run_at', event.target.value)}
                />
              </div>
            )}
            {editing?.owner_type === 'workflow' && (
              <p className="text-sm text-muted-foreground">
                {t('schedules.workflowReadonly')}
              </p>
            )}
            <div className="rounded-md border p-3">
              <div className="mb-2 text-sm font-medium">
                {t('schedules.preview')}
              </div>
              {previewWarning && (
                <div className="mb-2 flex items-center gap-2 text-sm text-amber-600">
                  <AlertTriangle className="size-4" />
                  {previewWarning}
                </div>
              )}
              {preview.length ? (
                <ul className="space-y-1 text-sm">
                  {preview.map((value) => (
                    <li key={value}>{formatDate(value)}</li>
                  ))}
                </ul>
              ) : (
                <p className="text-sm text-muted-foreground">
                  {t('schedules.noPreview')}
                </p>
              )}
            </div>
            <div className="grid gap-3 md:grid-cols-2">
              <div className="grid gap-2">
                <Label>{t('schedules.action')}</Label>
                <select
                  className="h-9 rounded-md border bg-background px-3 text-sm"
                  value={draft.action_type}
                  onChange={(event) =>
                    setField(
                      'action_type',
                      event.target.value as Draft['action_type'],
                    )
                  }
                >
                  <option value="agent">{t('schedules.actions.agent')}</option>
                  <option value="bot_message">
                    {t('schedules.actions.bot_message')}
                  </option>
                </select>
              </div>
              {draft.action_type === 'agent' ? (
                <div className="grid gap-2">
                  <Label>{t('schedules.agent')}</Label>
                  <select
                    className="h-9 rounded-md border bg-background px-3 text-sm"
                    value={draft.agent_uuid}
                    onChange={(event) =>
                      setField('agent_uuid', event.target.value)
                    }
                  >
                    <option value="">{t('schedules.selectAgent')}</option>
                    {agents.map((agent) => (
                      <option key={agent.uuid} value={agent.uuid}>
                        {agent.name}
                      </option>
                    ))}
                  </select>
                </div>
              ) : (
                <div className="grid gap-2">
                  <Label>{t('schedules.bot')}</Label>
                  <select
                    className="h-9 rounded-md border bg-background px-3 text-sm"
                    value={draft.bot_uuid}
                    onChange={(event) =>
                      setField('bot_uuid', event.target.value)
                    }
                  >
                    <option value="">{t('schedules.selectBot')}</option>
                    {bots.map((bot) => (
                      <option key={bot.uuid} value={bot.uuid}>
                        {bot.name}
                      </option>
                    ))}
                  </select>
                </div>
              )}
            </div>
            {draft.action_type === 'agent' ? (
              <>
                <div className="grid gap-2">
                  <Label>{t('schedules.prompt')}</Label>
                  <Textarea
                    value={draft.prompt_template}
                    onChange={(event) =>
                      setField('prompt_template', event.target.value)
                    }
                  />
                </div>
                <div className="grid gap-3 md:grid-cols-2">
                  <div className="grid gap-2">
                    <Label>{t('schedules.conversationMode')}</Label>
                    <select
                      className="h-9 rounded-md border bg-background px-3 text-sm"
                      value={draft.conversation_mode}
                      onChange={(event) =>
                        setField(
                          'conversation_mode',
                          event.target.value as Draft['conversation_mode'],
                        )
                      }
                    >
                      <option value="isolated">isolated</option>
                      <option value="target_session">target_session</option>
                    </select>
                  </div>
                  <div className="grid gap-2">
                    <Label>{t('schedules.delivery')}</Label>
                    <select
                      className="h-9 rounded-md border bg-background px-3 text-sm"
                      value={draft.delivery_mode}
                      onChange={(event) =>
                        setField(
                          'delivery_mode',
                          event.target.value as Draft['delivery_mode'],
                        )
                      }
                    >
                      <option value="none">
                        {t('schedules.deliveryNone')}
                      </option>
                      <option value="bot_target">
                        {t('schedules.deliveryBot')}
                      </option>
                    </select>
                  </div>
                </div>
              </>
            ) : (
              <div className="grid gap-2">
                <Label>{t('schedules.message')}</Label>
                <Textarea
                  value={draft.message}
                  onChange={(event) => setField('message', event.target.value)}
                />
              </div>
            )}
            {(draft.action_type === 'bot_message' ||
              draft.delivery_mode === 'bot_target') && (
              <div className="grid gap-3 md:grid-cols-2">
                <div className="grid gap-2">
                  <Label>{t('schedules.targetType')}</Label>
                  <Input
                    value={draft.target_type}
                    onChange={(event) =>
                      setField('target_type', event.target.value)
                    }
                  />
                </div>
                <div className="grid gap-2">
                  <Label>{t('schedules.targetId')}</Label>
                  <Input
                    value={draft.target_id}
                    onChange={(event) =>
                      setField('target_id', event.target.value)
                    }
                  />
                </div>
              </div>
            )}
            {draft.delivery_mode === 'bot_target' && (
              <div className="grid gap-2">
                <Label>{t('schedules.deliveryCondition')}</Label>
                <select
                  className="h-9 rounded-md border bg-background px-3 text-sm"
                  value={draft.delivery_condition}
                  onChange={(event) =>
                    setField(
                      'delivery_condition',
                      event.target.value as Draft['delivery_condition'],
                    )
                  }
                >
                  <option value="always">always</option>
                  <option value="on_failure">on_failure</option>
                  <option value="on_non_empty">on_non_empty</option>
                </select>
              </div>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditorOpen(false)}>
              {t('common.cancel')}
            </Button>
            <Button
              onClick={() => void saveDraft()}
              disabled={
                saving || !canManage || editing?.owner_type === 'workflow'
              }
            >
              {saving && <Loader2 className="mr-2 size-4 animate-spin" />}
              {t('common.save')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function Filter({
  label,
  value,
  onChange,
  options,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  options: Array<[string, string]>;
}) {
  return (
    <div className="grid gap-1">
      <Label>{label}</Label>
      <select
        className="h-9 rounded-md border bg-background px-3 text-sm"
        value={value}
        onChange={(event) => onChange(event.target.value)}
      >
        {options.map(([option, text]) => (
          <option key={option} value={option}>
            {text}
          </option>
        ))}
      </select>
    </div>
  );
}

function ScheduleRow({
  task,
  canManage,
  onSelect,
  onRuns,
  onEdit,
  onPause,
  onResume,
  onTrigger,
  onArchive,
  onDelete,
  t,
}: {
  task: ScheduledTask;
  canManage: boolean;
  onSelect: () => void;
  onRuns: () => void;
  onEdit: () => void;
  onPause: () => void;
  onResume: () => void;
  onTrigger: () => void;
  onArchive: () => void;
  onDelete: () => void;
  t: (key: string, options?: Record<string, unknown>) => string;
}) {
  const recentRuns = recentRunsForDisplay(task);
  return (
    <div className="flex flex-wrap items-center gap-3 p-4 hover:bg-muted/30">
      <button className="min-w-48 flex-1 text-left" onClick={onSelect}>
        <div className="flex items-center gap-2 font-medium">
          {task.name}
          {task.status === 'needs_rebind' && (
            <Badge variant="destructive">{t('schedules.needsRebind')}</Badge>
          )}
          {task.circuit_state === 'open' && (
            <Badge variant="destructive">{t('schedules.circuitOpen')}</Badge>
          )}
          {task.circuit_state === 'half_open' && (
            <Badge variant="outline">{t('schedules.circuitHalfOpen')}</Badge>
          )}
        </div>
        <div className="mt-1 text-xs text-muted-foreground">
          {scheduleDescription(task)} · {task.timezone}
        </div>
      </button>
      <div
        className="flex min-w-28 items-center gap-1"
        aria-label={t('schedules.recentRuns')}
      >
        {Array.from({ length: 5 }, (_, index) => {
          const run = recentRuns[index];
          return (
            <Circle
              key={`${task.uuid}-${index}`}
              className={`size-3 fill-current ${statusClass(run?.status || 'empty')}`}
              aria-label={run?.status || 'empty'}
            />
          );
        })}
      </div>
      <div className="min-w-36 text-xs text-muted-foreground">
        <div>
          {t('schedules.nextRun')}: {formatDate(task.next_run_at)}
        </div>
        <div>
          {t('schedules.failures')}: {task.consecutive_failures || 0}
        </div>
      </div>
      <Badge variant={task.status === 'active' ? 'default' : 'secondary'}>
        {t(`schedules.statuses.${task.status}`)}
      </Badge>
      <div className="flex flex-wrap gap-1">
        {task.status === 'active' && canManage ? (
          <Button
            size="icon"
            variant="ghost"
            title={t('schedules.pause')}
            onClick={onPause}
          >
            <Pause className="size-4" />
          </Button>
        ) : canManage && task.status === 'paused' ? (
          <Button
            size="icon"
            variant="ghost"
            title={t('schedules.resume')}
            onClick={onResume}
          >
            <Play className="size-4" />
          </Button>
        ) : null}
        {canManage && (
          <Button
            size="icon"
            variant="ghost"
            title={t('schedules.trigger')}
            onClick={onTrigger}
          >
            <Play className="size-4" />
          </Button>
        )}
        <Button
          size="icon"
          variant="ghost"
          title={t('schedules.runs')}
          onClick={onRuns}
        >
          <ChevronRight className="size-4" />
        </Button>
        {canManage && (
          <Button
            size="icon"
            variant="ghost"
            title={t('common.edit')}
            onClick={onEdit}
          >
            <Clock3 className="size-4" />
          </Button>
        )}
        {canManage && (
          <Button
            size="icon"
            variant="ghost"
            title={t('schedules.archive')}
            onClick={onArchive}
          >
            <X className="size-4" />
          </Button>
        )}
        {canManage && (
          <Button
            size="icon"
            variant="ghost"
            title={t('common.delete')}
            onClick={onDelete}
          >
            <Trash2 className="size-4" />
          </Button>
        )}
      </div>
    </div>
  );
}

function TaskDetails({
  task,
  canManage,
  onRuns,
  onClose,
  navigate,
  t,
}: {
  task: ScheduledTask;
  canManage: boolean;
  onRuns: () => void;
  onClose: () => void;
  navigate: ReturnType<typeof useNavigate>;
  t: (key: string) => string;
}) {
  return (
    <Card className="fixed inset-x-4 bottom-4 z-20 max-h-[50vh] overflow-auto shadow-lg md:inset-x-auto md:right-6 md:w-[28rem]">
      <CardHeader className="flex flex-row items-center justify-between">
        <CardTitle className="text-base">{task.name}</CardTitle>
        <Button size="icon" variant="ghost" onClick={onClose}>
          <X className="size-4" />
        </Button>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        <DetailLine
          label={t('common.description')}
          value={task.description || '—'}
        />
        <DetailLine
          label={t('schedules.owner')}
          value={`${task.owner_type} · ${task.owner_ref || '—'}`}
        />
        <DetailLine label={t('schedules.action')} value={task.action_type} />
        <DetailLine
          label={t('schedules.schedule')}
          value={`${scheduleDescription(task)} · ${task.timezone}`}
        />
        <pre className="max-h-32 overflow-auto rounded bg-muted p-2 text-xs">
          {JSON.stringify(task.action_spec, null, 2)}
        </pre>
        <div className="flex gap-2">
          <Button onClick={onRuns}>{t('schedules.runs')}</Button>
          {canManage && (
            <Button
              variant="outline"
              onClick={() => navigate('/home/monitoring')}
            >
              <ExternalLink className="mr-2 size-4" />
              {t('schedules.openMonitoring')}
            </Button>
          )}
        </div>
      </CardContent>
    </Card>
  );
}

function DetailLine({ label, value }: { label: string; value: string }) {
  return (
    <div className="grid grid-cols-[7rem_1fr] gap-2">
      <span className="text-muted-foreground">{label}</span>
      <span className="break-words">{value}</span>
    </div>
  );
}

function RunCard({
  run,
  canManage,
  onCancel,
  navigate,
  t,
}: {
  run: ScheduledTaskRun;
  canManage: boolean;
  onCancel: () => void;
  navigate: ReturnType<typeof useNavigate>;
  t: (key: string) => string;
}) {
  const targets = targetsForDisplay(run);
  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
        <CardTitle className={`text-sm ${statusClass(run.status)}`}>
          {run.status}
        </CardTitle>
        {run.status === 'running' && canManage && (
          <Button variant="outline" size="sm" onClick={onCancel}>
            {t('schedules.cancel')}
          </Button>
        )}
      </CardHeader>
      <CardContent className="space-y-2 text-xs">
        <DetailLine
          label={t('schedules.scheduledFor')}
          value={formatDate(run.scheduled_for)}
        />
        <DetailLine
          label={t('schedules.startedAt')}
          value={formatDate(run.started_at)}
        />
        <DetailLine
          label={t('schedules.errorBucket')}
          value={run.error_bucket || '—'}
        />
        <DetailLine
          label={t('schedules.reason')}
          value={run.status_reason || run.error_message || '—'}
        />
        {(run.agent_run_id || run.monitoring_message_id) && (
          <Button
            variant="link"
            className="h-auto p-0"
            onClick={() => navigate('/home/monitoring')}
          >
            {t('schedules.openMonitoring')}
          </Button>
        )}
        {targets.length ? (
          <div className="border-t pt-2">
            <div className="mb-1 font-medium">{t('schedules.targets')}</div>
            {targets.map((target) => (
              <div
                key={target.uuid || target.target_index}
                className="grid grid-cols-3 gap-2"
              >
                <span>#{target.target_index + 1}</span>
                <span>
                  {target.target_type}:{target.target_id}
                </span>
                <span className={statusClass(target.status || '')}>
                  {target.status || '—'}
                </span>
              </div>
            ))}
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}
