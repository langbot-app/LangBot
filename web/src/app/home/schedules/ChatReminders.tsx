import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { AlarmClock, X } from 'lucide-react';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { backendClient } from '@/app/infra/http';
import type { ScheduledTask } from '@/app/infra/entities/schedule';
import { formatDateTime, scheduleDescription, sessionTarget } from './helpers';

/** Reminders set in one chat, shown where its messages are read. */
export default function ChatReminders({
  botId,
  sessionId,
  canManage,
}: {
  botId: string;
  sessionId: string;
  canManage: boolean;
}) {
  const { t } = useTranslation();
  const [tasks, setTasks] = useState<ScheduledTask[]>([]);
  const target = sessionTarget(sessionId);
  const ownerRef = target
    ? `${botId}:${target.target_type}_${target.target_id}`
    : null;

  const load = useCallback(async () => {
    if (!ownerRef) return [];
    const { schedules } = await backendClient.getSchedules({
      owner_type: 'conversation',
    });
    return schedules.filter(
      (task) =>
        task.owner_ref === ownerRef &&
        (task.status === 'active' || task.status === 'paused'),
    );
  }, [ownerRef]);

  useEffect(() => {
    let cancelled = false;
    setTasks([]);
    load()
      .then((items) => !cancelled && setTasks(items))
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [load]);

  if (!tasks.length) return null;

  async function cancel(task: ScheduledTask) {
    try {
      await backendClient.archiveSchedule(task.uuid);
      toast.success(t('schedules.archived'));
      setTasks(await load());
    } catch (cause) {
      toast.error(
        (cause as { msg?: string }).msg || t('schedules.operationFailed'),
      );
    }
  }

  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button variant="outline" size="sm" className="h-7 shrink-0 gap-1.5">
          <AlarmClock className="size-3.5" />
          {t('schedules.reminders', { count: tasks.length })}
        </Button>
      </PopoverTrigger>
      <PopoverContent className="max-h-80 w-80 overflow-y-auto p-2" align="end">
        <ul className="space-y-1" data-testid="chat-reminders">
          {tasks.map((task) => (
            <li
              key={task.uuid}
              className="flex items-start gap-2 rounded-(--lb-radius-button) p-2 text-sm hover:bg-muted focus-within:bg-muted"
            >
              <Link
                to={`/home/schedules?task=${task.uuid}`}
                className="min-w-0 flex-1 hover:underline"
              >
                <span className="line-clamp-2">{task.name}</span>
                <span className="block text-xs text-muted-foreground">
                  {scheduleDescription(task, t)}
                  {task.status === 'paused'
                    ? ` · ${t('schedules.statuses.paused')}`
                    : task.next_run_at &&
                      task.schedule_type !== 'once' &&
                      ` · ${formatDateTime(task.next_run_at)}`}
                </span>
              </Link>
              {canManage && (
                <Button
                  variant="ghost"
                  size="icon"
                  className="size-7 shrink-0"
                  aria-label={t('schedules.cancelReminder')}
                  title={t('schedules.cancelReminder')}
                  onClick={() => void cancel(task)}
                >
                  <X className="size-3.5" />
                </Button>
              )}
            </li>
          ))}
        </ul>
      </PopoverContent>
    </Popover>
  );
}
