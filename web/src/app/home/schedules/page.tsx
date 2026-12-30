import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { AlertTriangle, Loader2, Plus, RefreshCw, Search } from 'lucide-react';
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
import { Badge } from '@/components/ui/badge';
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
  scheduleDescription,
  serverDate,
} from './helpers';
import { ActionTile, Choice, RunDots, StateBadge, taskState } from './parts';
import ScheduleEditor from './ScheduleEditor';
import ScheduleSheet from './ScheduleSheet';
import TaskActions, { type TaskOperations } from './TaskActions';

type View =
  'all' | 'active' | 'paused' | 'attention' | 'completed' | 'archived';
const VIEWS: View[] = [
  'all',
  'active',
  'paused',
  'attention',
  'completed',
  'archived',
];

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
        ['failed', 'interrupted'].includes(task.last_run_status || ''))
    );
  if (view === 'active') return state === 'active' || state === 'circuit';
  return state === view;
}

type Confirm =
  | { kind: 'remove' | 'archive'; task: ScheduledTask }
  | { kind: 'resume'; task: ScheduledTask; runAt: string };

export default function SchedulesPage() {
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
  const [openId, setOpenId] = useState<string | null>(null);
  const [sheetTab, setSheetTab] = useState<'overview' | 'runs'>('overview');
  const [editorOpen, setEditorOpen] = useState(false);
  const [editing, setEditing] = useState<ScheduledTask | null>(null);
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const [version, setVersion] = useState(0);

  const load = useCallback(async () => {
    if (!canView) return;
    setError(null);
    try {
      const result = await backendClient.getSchedules({
        include_archived: true,
      });
      setTasks(result.schedules || []);
    } catch (cause) {
      setError((cause as { msg?: string }).msg || t('schedules.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [canView, t]);

  useEffect(() => {
    void load();
  }, [load]);

  // Deep links (e.g. from a workflow's schedule start) open one task.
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
    const task = searchParams.get('task');
    if (!task) return;
    setSheetTab(searchParams.get('tab') === 'runs' ? 'runs' : 'overview');
    setOpenId(task);
    setSearchParams({}, { replace: true });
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
      runs: (task) => {
        setSheetTab('runs');
        setOpenId(task.uuid);
      },
      archive: (task) => setConfirm({ kind: 'archive', task }),
      remove: (task) => setConfirm({ kind: 'remove', task }),
      cancelRun: (task: ScheduledTask, item: ScheduledTaskRun) =>
        run(
          () => backendClient.cancelScheduleRun(task.uuid, item.uuid),
          t('schedules.cancelled'),
        ),
    }),
    [navigate, run, t],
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
      if (openId === task.uuid) setOpenId(null);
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
        void load();
        setVersion((value) => value + 1);
      }}
    />
  );
  if (canManage && editorOpen && !editing) return editor;

  return (
    <div className="mx-auto flex h-full min-h-0 w-full max-w-7xl flex-col gap-4 px-1 pt-3 sm:px-3 sm:pt-6">
      <h1 className="text-[26px] font-semibold tracking-tight sm:text-[30px]">
        {t('schedules.title')}
      </h1>
      <div className="flex flex-wrap items-center gap-2">
        <Tabs
          value={view}
          onValueChange={(value) => setView(value as View)}
          className="min-w-0 max-w-full"
        >
          <TabsList className="max-w-full justify-start overflow-x-auto">
            {VIEWS.map((item) => (
              <TabsTrigger key={item} value={item} className="gap-1.5">
                {t(`schedules.views.${item}`)}
                {counts[item] > 0 && (
                  <span
                    className={cn(
                      'rounded-full px-1.5 text-[11px] tabular-nums',
                      item === 'attention'
                        ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                        : 'bg-muted-foreground/10 text-muted-foreground',
                    )}
                  >
                    {counts[item]}
                  </span>
                )}
              </TabsTrigger>
            ))}
          </TabsList>
        </Tabs>
        <div className="ml-auto flex w-full items-center gap-2 sm:w-auto">
          <div className="relative min-w-0 flex-1 sm:w-52 sm:flex-none">
            <Search className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input
              className="pl-8"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder={t('schedules.searchPlaceholder')}
              aria-label={t('common.search')}
            />
          </div>
          <Choice
            className="w-32 shrink-0"
            label={t('schedules.owner')}
            value={source}
            onChange={(value) => setSource(value as ScheduleOwnerType | 'all')}
            options={(
              ['all', 'user', 'conversation', 'workflow', 'plugin'] as const
            ).map((value) => ({
              value,
              label:
                value === 'all'
                  ? t('schedules.allSources')
                  : t(`schedules.owners.${value}`),
            }))}
          />
          <Button
            variant="outline"
            size="icon"
            className="size-10"
            onClick={() => void load()}
            aria-label={t('common.refresh')}
            title={t('common.refresh')}
          >
            <RefreshCw className="size-4" />
          </Button>
          {canManage && (tasks.length > 0 || loading || error) && (
            <Button
              className="shrink-0"
              aria-label={t('schedules.create')}
              onClick={() => {
                setEditing(null);
                setEditorOpen(true);
              }}
            >
              <Plus className="size-4" />
              <span className="hidden sm:inline">{t('schedules.create')}</span>
            </Button>
          )}
        </div>
      </div>

      {error && (
        <div className="flex items-center gap-2 rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm text-destructive">
          <AlertTriangle className="size-4" />
          {error}
        </div>
      )}

      {loading ? (
        <div className="flex flex-1 items-center justify-center">
          <Loader2 className="size-5 animate-spin text-muted-foreground" />
        </div>
      ) : tasks.length === 0 && !error ? (
        <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-4 overflow-y-auto px-4 text-center">
          <img src="/brand/schedule.svg" alt="" width="48" height="48" />
          <div>
            <p className="text-xl font-semibold">{t('schedules.emptyTitle')}</p>
            <p className="mt-1 max-w-md text-sm text-muted-foreground">
              {t('schedules.emptyHint')}
            </p>
          </div>
          {canManage && (
            <Button
              onClick={() => {
                setEditing(null);
                setEditorOpen(true);
              }}
            >
              <Plus className="size-4" />
              {t('schedules.create')}
            </Button>
          )}
        </div>
      ) : visible.length === 0 ? (
        <div className="py-10 text-center text-sm text-muted-foreground">
          {t('schedules.empty')}
        </div>
      ) : (
        <ul className="min-h-0 flex-1 space-y-1 overflow-y-auto">
          {visible.map((task) => (
            <li
              key={task.uuid}
              data-testid="schedule-row"
              className="group flex cursor-pointer flex-wrap items-center gap-x-4 gap-y-2 rounded-(--lb-radius-card) px-3 py-3 transition-colors hover:bg-muted focus-within:bg-muted"
              onClick={() => {
                setSheetTab('overview');
                setOpenId(task.uuid);
              }}
            >
              <ActionTile type={task.action_type} />
              <div className="min-w-0 flex-1 basis-56">
                <button
                  type="button"
                  className="flex max-w-full items-center gap-2 text-left font-medium"
                >
                  <span className="truncate">{task.name}</span>
                  {task.owner_type !== 'user' && (
                    <Badge variant="secondary" className="font-normal">
                      {t(`schedules.owners.${task.owner_type}`)}
                    </Badge>
                  )}
                </button>
                <p className="truncate text-xs text-muted-foreground">
                  {scheduleDescription(task, t)}
                  <span className="mx-1.5">·</span>
                  {t(`schedules.actions.${task.action_type}`)}
                </p>
              </div>
              <div className="flex w-full items-center gap-3 pl-13 sm:w-auto sm:gap-4 sm:pl-0">
                <div
                  className="text-xs sm:w-32"
                  title={formatDateTime(task.next_run_at)}
                >
                  <div className="hidden text-muted-foreground sm:block">
                    {t('schedules.nextRun')}
                  </div>
                  <div className="tabular-nums">
                    {task.status === 'active' && task.next_run_at
                      ? relativeTime(task.next_run_at, i18n.language)
                      : '—'}
                  </div>
                </div>
                <div className="hidden sm:block">
                  <RunDots task={task} />
                </div>
                <div className="sm:w-24">
                  <StateBadge task={task} />
                </div>
                <div className="ml-auto">
                  <TaskActions
                    task={task}
                    canManage={canManage}
                    operations={operations}
                    variant="row"
                  />
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}

      <ScheduleSheet
        task={openTask}
        open={!!openTask}
        onOpenChange={(open) => !open && setOpenId(null)}
        tab={sheetTab}
        onTabChange={setSheetTab}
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
