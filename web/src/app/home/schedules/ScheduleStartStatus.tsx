import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { History, Pause, Play, Zap } from 'lucide-react';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import type { ScheduledTask } from '@/app/infra/entities/schedule';
import { formatDateTime, relativeTime } from './helpers';
import { RunDots, StateBadge } from './parts';

/**
 * The scheduled task behind a workflow's schedule start, shown on the canvas:
 * when it runs next, how the last runs went, and the controls people need
 * without leaving the workflow.
 */
export default function ScheduleStartStatus({
  workflowId,
  startId,
}: {
  workflowId: string;
  startId: string;
}) {
  const { t, i18n } = useTranslation();
  const workspace = useCurrentWorkspace();
  const canManage = workspace?.permissions.includes('resource.manage') ?? false;
  const [task, setTask] = useState<ScheduledTask | null | undefined>(undefined);

  const load = useCallback(async () => {
    try {
      const { schedules } = await backendClient.getSchedules({
        owner_type: 'workflow',
      });
      setTask(
        schedules.find(
          (item) =>
            item.owner_ref === workflowId &&
            item.owner_key === startId &&
            item.status !== 'archived',
        ) ?? null,
      );
    } catch {
      setTask(null);
    }
  }, [startId, workflowId]);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(), 30000);
    return () => window.clearInterval(timer);
  }, [load]);

  async function act(action: () => Promise<unknown>, message: string) {
    try {
      await action();
      toast.success(message);
    } catch (cause) {
      toast.error(
        (cause as { msg?: string }).msg || t('schedules.operationFailed'),
      );
    } finally {
      await load();
    }
  }

  if (task === undefined) return null;
  if (task === null)
    return (
      <p
        className="rounded-(--lb-radius-button) bg-muted/70 p-3 text-xs text-muted-foreground"
        data-testid="schedule-start-status"
      >
        {t('schedules.startStatus.notSaved')}
      </p>
    );

  const active = task.status === 'active';
  return (
    <div
      className="grid gap-2.5 rounded-(--lb-radius-button) border border-border/70 bg-muted/70 p-3"
      data-testid="schedule-start-status"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="min-w-0 text-xs">
          <div className="text-muted-foreground">{t('schedules.nextRun')}</div>
          <div
            className="truncate tabular-nums"
            title={formatDateTime(task.next_run_at)}
          >
            {active && task.next_run_at
              ? `${formatDateTime(task.next_run_at)} · ${relativeTime(task.next_run_at, i18n.language)}`
              : '—'}
          </div>
        </div>
        <StateBadge task={task} />
      </div>
      <div className="flex flex-wrap items-center gap-1.5">
        <RunDots task={task} />
        <div className="ml-auto flex items-center gap-1">
          {canManage && active && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-7 px-2 text-xs"
              onClick={() =>
                void act(
                  () => backendClient.triggerSchedule(task.uuid),
                  t('schedules.triggered'),
                )
              }
            >
              <Zap className="size-3.5" />
              {t('schedules.trigger')}
            </Button>
          )}
          {canManage && (active || task.status === 'paused') && (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-7"
              title={active ? t('schedules.pause') : t('schedules.resume')}
              aria-label={active ? t('schedules.pause') : t('schedules.resume')}
              onClick={() =>
                void act(
                  () =>
                    active
                      ? backendClient.pauseSchedule(task.uuid)
                      : backendClient.resumeSchedule(task.uuid),
                  active ? t('schedules.paused') : t('schedules.resumed'),
                )
              }
            >
              {active ? (
                <Pause className="size-3.5" />
              ) : (
                <Play className="size-3.5" />
              )}
            </Button>
          )}
          <Button
            asChild
            variant="ghost"
            size="icon"
            className="size-7"
            title={t('schedules.runs')}
          >
            <Link
              to={`/home/schedules?task=${task.uuid}&tab=runs`}
              aria-label={t('schedules.runs')}
            >
              <History className="size-3.5" />
            </Link>
          </Button>
        </div>
      </div>
    </div>
  );
}
