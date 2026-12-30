import { useCallback, useEffect, useMemo, useState, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate, useSearchParams } from 'react-router-dom';
import {
  AlertTriangle,
  ChevronRight,
  Loader2,
  Plus,
  RefreshCw,
  Search,
  X,
} from 'lucide-react';
import { toast } from 'sonner';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { cn } from '@/lib/utils';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import type {
  ScheduleOwnerType,
  ScheduledTask,
  ScheduledTaskRun,
} from '@/app/infra/entities/schedule';
import {
  formatDateTime,
  relativeTime,
  recentRunsForDisplay,
  scheduleDescription,
  serverDate,
} from './helpers';
import { ActionTile, Choice, RunDots, StateBadge, taskState } from './parts';
import { SchedulePlan } from './SchedulePlan';
import ScheduleEditor from './ScheduleEditor';
import ScheduleSheet from './ScheduleSheet';
import TaskActions, { type TaskOperations } from './TaskActions';

type View =
  'all' | 'active' | 'paused' | 'attention' | 'completed' | 'archived';
const VIEWS: View[] = [
  'all',
  'attention',
  'active',
  'paused',
  'completed',
  'archived',
];

function latestStatus(task: ScheduledTask) {
  return task.last_run_status || recentRunsForDisplay(task).at(-1)?.status;
}

function inView(task: ScheduledTask, view: View): boolean {
  const state = taskState(task);
  if (view === 'archived') return state === 'archived';
  if (state === 'archived') return false;
  if (view === 'all') return true;
  if (view === 'attention')
    return (
      state === 'needs_rebind' ||
      state === 'circuit' ||
      (state === 'active' &&
        ['failed', 'interrupted', 'misfired'].includes(
          latestStatus(task) || '',
        ))
    );
  if (view === 'active') return state === 'active' || state === 'circuit';
  return state === view;
}

type Confirm =
  | { kind: 'remove' | 'archive'; task: ScheduledTask }
  | { kind: 'resume'; task: ScheduledTask; runAt: string };

export default function SchedulesPage() {
  const workspace = useCurrentWorkspace();
  return <ScheduleList key={workspace?.workspace.uuid} />;
}

function ScheduleList() {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const workspace = useCurrentWorkspace();
  const canView = workspace?.permissions.includes('resource.view') ?? false;
  const canManage = workspace?.permissions.includes('resource.manage') ?? false;
  const [tasks, setTasks] = useState<ScheduledTask[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [view, setView] = useState<View>('all');
  const [source, setSource] = useState<ScheduleOwnerType | 'all'>('all');
  const [query, setQuery] = useState('');
  const openId = searchParams.get('task');
  const sheetTab = searchParams.get('tab') === 'runs' ? 'runs' : 'overview';
  const showTask = useCallback(
    (id: string | null, tab: 'overview' | 'runs' = 'overview') => {
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current);
          if (id) next.set('task', id);
          else next.delete('task');
          if (id && tab === 'runs') next.set('tab', 'runs');
          else next.delete('tab');
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );
  const [editorOpen, setEditorOpen] = useState(false);
  const [editing, setEditing] = useState<ScheduledTask | null>(null);
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const [version, setVersion] = useState(0);

  const lastRequest = useRef(0);
  const load = useCallback(async () => {
    if (!canView) return;
    const request = ++lastRequest.current;
    try {
      const result = await backendClient.getSchedules({
        include_archived: true,
      });
      if (request !== lastRequest.current) return;
      setError(null);
      setTasks(result.schedules || []);
    } catch (cause) {
      if (request !== lastRequest.current) return;
      setError((cause as { msg?: string }).msg || t('schedules.loadFailed'));
    } finally {
      if (request === lastRequest.current) setLoading(false);
    }
  }, [canView, t]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    // The sidebar "New" menu links here to start a new schedule.
    if (searchParams.get('action') === 'create') {
      if (!workspace) return;
      if (canManage) {
        setEditing(null);
        setEditorOpen(true);
      }
      setSearchParams({}, { replace: true });
      return;
    }
  }, [searchParams, setSearchParams, workspace, canManage]);

  // Next-run times and run dots move on their own; keep them fresh.
  useEffect(() => {
    if (!canView) return;
    const timer = window.setInterval(() => void load(), 30000);
    return () => window.clearInterval(timer);
  }, [canView, load]);

  const counts = useMemo(
    () =>
      Object.fromEntries(
        VIEWS.map((item) => [
          item,
          tasks.filter((task) => inView(task, item)).length,
        ]),
      ) as Record<View, number>,
    [tasks],
  );

  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return tasks
      .filter((task) => inView(task, view))
      .filter((task) => source === 'all' || task.owner_type === source)
      .filter(
        (task) =>
          !needle ||
          task.name.toLowerCase().includes(needle) ||
          (task.description || '').toLowerCase().includes(needle),
      )
      .sort((a, b) => {
        // Soonest first; tasks without a next run go last.
        const next = (task: ScheduledTask) =>
          task.next_run_at && task.status === 'active'
            ? (serverDate(task.next_run_at)?.valueOf() ?? 0)
            : Number.MAX_SAFE_INTEGER;
        return next(a) - next(b) || a.name.localeCompare(b.name);
      });
  }, [query, source, tasks, view]);

  const openTask = tasks.find((task) => task.uuid === openId) || null;

  const run = useCallback(
    async (action: () => Promise<unknown>, message: string) => {
      try {
        await action();
        toast.success(message);
      } catch (cause) {
        toast.error(
          (cause as { msg?: string }).msg || t('schedules.operationFailed'),
        );
      } finally {
        await load();
        setVersion((value) => value + 1);
      }
    },
    [load, t],
  );

  const operations: TaskOperations = useMemo(
    () => ({
      trigger: (task) =>
        run(
          () => backendClient.triggerSchedule(task.uuid),
          t('schedules.triggered'),
        ),
      pause: (task) =>
        run(
          () => backendClient.pauseSchedule(task.uuid),
          t('schedules.paused'),
        ),
      resume: async (task) => {
        const expiredOnce =
          task.schedule_type === 'once' &&
          (serverDate(task.run_at) ?? new Date(0)) <= new Date();
        if (expiredOnce) {
          setConfirm({ kind: 'resume', task, runAt: '' });
          return;
        }
        await run(
          () => backendClient.resumeSchedule(task.uuid),
          t('schedules.resumed'),
        );
      },
      edit: (task) => {
        // A workflow's start step owns its schedule and action.
        if (task.owner_type === 'workflow' && task.owner_ref) {
          navigate(`/home/workflows?id=${task.owner_ref}`);
          return;
        }
        setEditing(task);
        setEditorOpen(true);
      },
      runs: (task) => showTask(task.uuid, 'runs'),
      archive: (task) => setConfirm({ kind: 'archive', task }),
      remove: (task) => setConfirm({ kind: 'remove', task }),
      cancelRun: (task: ScheduledTask, item: ScheduledTaskRun) =>
        run(
          () => backendClient.cancelScheduleRun(task.uuid, item.uuid),
          t('schedules.cancelled'),
        ),
    }),
    [navigate, run, showTask, t],
  );

  async function confirmAction() {
    if (!confirm) return;
    const { task } = confirm;
    if (confirm.kind === 'resume') {
      const date = new Date(confirm.runAt);
      if (Number.isNaN(date.valueOf()) || date <= new Date()) {
        toast.error(t('schedules.invalidRunAt'));
        return;
      }
      setConfirm(null);
      await run(
        () => backendClient.resumeSchedule(task.uuid, date.toISOString()),
        t('schedules.resumed'),
      );
      return;
    }
    setConfirm(null);
    if (confirm.kind === 'archive')
      await run(
        () => backendClient.archiveSchedule(task.uuid),
        t('schedules.archived'),
      );
    else {
      if (openId === task.uuid) showTask(null);
      await run(
        () => backendClient.deleteSchedule(task.uuid),
        t('schedules.deleted'),
      );
    }
  }

  if (!canView) {
    return (
      <div className="p-6 text-sm text-muted-foreground">
        {t('schedules.noPermission')}
      </div>
    );
  }

  const editor = (
    <ScheduleEditor
      open={editorOpen}
      onOpenChange={setEditorOpen}
      task={editing}
      onSaved={() => {
        if (!editing) {
          setQuery('');
          setSource('all');
          setView('all');
        }
        void load();
        setVersion((value) => value + 1);
      }}
    />
  );
  if (canManage && editorOpen && !editing) return editor;

  const empty = !tasks.length && !loading && !error;
  const create = canManage && (
    <Button
      className="max-w-full h-auto min-h-10 whitespace-normal"
      onClick={() => {
        setEditing(null);
        setEditorOpen(true);
      }}
    >
      <Plus /> {t('schedules.create')}
    </Button>
  );
  const sources = (
    ['all', 'user', 'conversation', 'workflow', 'plugin'] as const
  ).map((value) => ({
    value,
    label:
      value === 'all'
        ? t('schedules.allSources')
        : t('schedules.owners.' + value),
  }));
  return (
    <div className="@container mx-auto h-full w-full max-w-[1104px]">
      <div className="flex h-full min-h-0 flex-col gap-5 overflow-y-auto px-1 pt-3 pb-4 @lg:px-5 @lg:pt-6">
        {!empty && (
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h1 className="text-[26px] font-semibold tracking-tight @lg:text-[30px]">
              {t('schedules.title')}
            </h1>
            <div className="flex flex-wrap items-center gap-1">
              <SchedulePlan />
              {create}
            </div>
          </div>
        )}

        {error && (
          <div
            role="alert"
            className="flex flex-wrap items-center gap-2 rounded-(--lb-radius-card) bg-destructive/5 p-3 text-sm text-destructive"
          >
            <AlertTriangle className="size-4 shrink-0" />
            <span className="min-w-0 flex-1 wrap-anywhere">{error}</span>
            <Button variant="outline" size="sm" onClick={() => void load()}>
              {t('common.retry')}
            </Button>
          </div>
        )}

        {loading ? (
          <div className="flex flex-1 items-center justify-center">
            <Loader2 className="size-5 animate-spin text-muted-foreground" />
          </div>
        ) : empty ? (
          <div className="mx-auto flex max-w-lg flex-col items-center gap-4 px-3 py-14 text-center @lg:py-24">
            <img src="/brand/schedule.svg" alt="" width="64" height="64" />
            <h1 className="text-2xl font-semibold tracking-tight @lg:text-[28px]">
              {t('schedules.emptyTitle')}
            </h1>
            <p className="max-w-md text-sm leading-relaxed text-muted-foreground">
              {t('schedules.emptyHint')}
            </p>
            <div className="mt-2 flex flex-wrap items-center justify-center gap-2">
              {create}
              <SchedulePlan />
            </div>
          </div>
        ) : (
          tasks.length > 0 && (
            <>
              <div className="flex flex-col gap-3">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <div className="relative min-w-0 flex-1 basis-46 @xl:max-w-xs">
                    <Search className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" />
                    <Input
                      className={cn(
                        'ps-9 placeholder:text-ellipsis',
                        query ? 'pe-9' : 'pe-2',
                      )}
                      value={query}
                      onChange={(event) => setQuery(event.target.value)}
                      placeholder={t('schedules.searchPlaceholder')}
                      aria-label={t('common.search')}
                    />
                    {query && (
                      <Button
                        className="absolute right-1 top-1 size-8"
                        size="icon"
                        variant="ghost"
                        aria-label={t('common.clear')}
                        onClick={() => setQuery('')}
                      >
                        <X />
                      </Button>
                    )}
                  </div>
                  <div className="flex min-w-0 max-w-full grow items-center gap-2 @sm:grow-0">
                    <Choice
                      className="min-w-0 flex-1"
                      label={t('schedules.owner')}
                      value={source}
                      onChange={(value) =>
                        setSource(value as ScheduleOwnerType | 'all')
                      }
                      options={sources}
                    />
                    <Button
                      variant="outline"
                      size="icon"
                      className="size-10"
                      onClick={() => void load()}
                      aria-label={t('common.refresh')}
                      title={t('common.refresh')}
                    >
                      <RefreshCw />
                    </Button>
                  </div>
                </div>
                <Tabs
                  value={view}
                  onValueChange={(value) => setView(value as View)}
                  className="min-w-0 max-w-full"
                >
                  <TabsList className="grid h-auto w-full grid-cols-3 gap-1 rounded-none bg-transparent p-0 pb-1 @lg:flex @lg:flex-wrap @lg:justify-start">
                    {VIEWS.map((item) => (
                      <TabsTrigger
                        key={item}
                        value={item}
                        className="h-auto min-h-9 min-w-0 max-w-full flex-none gap-1 px-1 py-1.5 text-xs whitespace-normal wrap-anywhere shadow-none @lg:gap-2 @lg:px-3 @lg:text-sm data-[state=active]:bg-(--lb-selection) data-[state=active]:inset-ring data-[state=active]:inset-ring-(--lb-link)/25 data-[state=active]:text-(--lb-link) data-[state=active]:shadow-none"
                      >
                        {t('schedules.views.' + item)}
                        {counts[item] > 0 && (
                          <span
                            className={cn(
                              'text-xs tabular-nums',
                              item === 'attention'
                                ? 'rounded-full bg-amber-500/15 px-1.5 text-amber-800 dark:text-amber-300'
                                : 'opacity-75',
                            )}
                          >
                            {counts[item]}
                          </span>
                        )}
                      </TabsTrigger>
                    ))}
                  </TabsList>
                </Tabs>
              </div>
              {visible.length === 0 ? (
                <div className="space-y-3 py-10 text-center text-sm text-muted-foreground">
                  <p>{t('schedules.empty')}</p>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      setView('all');
                      setSource('all');
                      setQuery('');
                    }}
                  >
                    {t('knowledgeTasks.reset')}
                  </Button>
                </div>
              ) : (
                <div>
                  <div
                    className="hidden grid-cols-[minmax(0,1fr)_8rem_7rem_6.5rem_6rem] items-center gap-3 rounded-(--lb-radius-button) bg-muted/75 px-4 py-3 text-xs font-medium text-muted-foreground @3xl:grid"
                    aria-hidden="true"
                  >
                    <span>{t('knowledgeTasks.task')}</span>
                    <span>{t('schedules.nextRun')}</span>
                    <span>{t('schedules.lastRun')}</span>
                    <span>{t('monitoring.execution.columns.status')}</span>
                  </div>
                  <ul className="space-y-2 @3xl:mt-1 @3xl:space-y-0.5">
                    {visible.map((task) => {
                      const nextRun =
                        task.status === 'active' && task.next_run_at;
                      const outcome = latestStatus(task);
                      return (
                        <li
                          key={task.uuid}
                          data-testid="schedule-row"
                          className="group grid cursor-pointer grid-cols-[minmax(0,1fr)_minmax(6rem,auto)] items-center gap-x-3 gap-y-3 rounded-(--lb-radius-card) bg-muted/50 p-4 transition-colors hover:bg-muted focus-within:bg-muted @3xl:bg-transparent @3xl:hover:bg-muted/60 @3xl:focus-within:bg-muted/60 @3xl:grid-cols-[minmax(0,1fr)_8rem_7rem_6.5rem_6rem]"
                          onClick={() => showTask(task.uuid)}
                        >
                          <div className="col-span-2 flex min-w-0 items-center gap-3 @3xl:col-span-1">
                            <ActionTile type={task.action_type} />
                            <div className="min-w-0 flex-1">
                              <button
                                type="button"
                                className="flex max-w-full items-center gap-2 rounded text-left text-[15px] font-semibold focus-visible:outline-ring"
                              >
                                <span title={task.name} className="truncate">
                                  {task.name}
                                </span>
                              </button>
                              <div className="mt-1 flex min-w-0 flex-wrap items-center gap-x-1.5 text-xs leading-5 text-muted-foreground">
                                <span className="wrap-anywhere">
                                  {scheduleDescription(task, t, task.timezone)}
                                </span>
                                <span aria-hidden="true">·</span>
                                <span>
                                  {task.owner_type === 'user'
                                    ? t('schedules.actions.' + task.action_type)
                                    : t('schedules.owners.' + task.owner_type)}
                                </span>
                              </div>
                            </div>
                          </div>
                          <div className="min-w-0 text-sm">
                            <div className="mb-0.5 text-xs text-muted-foreground @3xl:hidden">
                              {t('schedules.nextRun')}
                            </div>
                            <span className="tabular-nums">
                              {nextRun
                                ? relativeTime(nextRun, i18n.language)
                                : '—'}
                            </span>
                            {nextRun && (
                              <span
                                className="mt-0.5 hidden text-xs text-muted-foreground tabular-nums wrap-anywhere @3xl:block"
                                title={task.timezone}
                              >
                                {formatDateTime(nextRun, task.timezone)}
                              </span>
                            )}
                          </div>
                          <div className="min-w-0">
                            <button
                              type="button"
                              title={t('schedules.runs')}
                              aria-description={t('schedules.runs')}
                              className={cn(
                                'mb-1 flex max-w-full items-center gap-1 rounded text-left text-xs wrap-anywhere hover:underline focus-visible:outline-ring',
                                outcome &&
                                  [
                                    'failed',
                                    'interrupted',
                                    'misfired',
                                  ].includes(outcome)
                                  ? 'text-destructive'
                                  : 'text-muted-foreground',
                              )}
                              onClick={(event) => {
                                event.stopPropagation();
                                operations.runs(task);
                              }}
                            >
                              {outcome
                                ? t('schedules.runStatuses.' + outcome, {
                                    defaultValue: outcome,
                                  })
                                : t('schedules.neverRan')}
                              <ChevronRight
                                aria-hidden
                                className="size-3 shrink-0"
                              />
                            </button>
                            <RunDots task={task} />
                          </div>
                          <div className="min-w-0">
                            <StateBadge task={task} />
                          </div>
                          <div className="justify-self-end">
                            <TaskActions
                              task={task}
                              canManage={canManage}
                              operations={operations}
                              variant="row"
                            />
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                </div>
              )}
            </>
          )
        )}
      </div>
      <ScheduleSheet
        task={openTask}
        open={!!openTask}
        onOpenChange={(open) => !open && showTask(null)}
        tab={sheetTab}
        onTabChange={(tab) => showTask(openId, tab)}
        canManage={canManage}
        operations={operations}
        version={version}
      />

      {editing && editor}

      <AlertDialog
        open={!!confirm}
        onOpenChange={(open) => !open && setConfirm(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {confirm &&
                t(`schedules.confirm.${confirm.kind}.title`, {
                  name: confirm.task.name,
                })}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {confirm && t(`schedules.confirm.${confirm.kind}.description`)}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {confirm?.kind === 'resume' && (
            <Input
              type="datetime-local"
              aria-label={t('schedules.runAt')}
              value={confirm.runAt}
              onChange={(event) =>
                setConfirm({ ...confirm, runAt: event.target.value })
              }
            />
          )}
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction
              className={cn(
                confirm?.kind === 'remove' &&
                  'bg-destructive text-white hover:bg-destructive/90',
              )}
              onClick={(event) => {
                event.preventDefault();
                void confirmAction();
              }}
            >
              {confirm && t(`schedules.confirm.${confirm.kind}.action`)}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
