import { useTranslation } from 'react-i18next';
import {
  Archive,
  History,
  MoreHorizontal,
  Pause,
  Pencil,
  Play,
  RotateCcw,
  Trash2,
  Zap,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import type {
  ScheduledTask,
  ScheduledTaskRun,
} from '@/app/infra/entities/schedule';
import { isSandboxEditLocked, isSandboxGroupLocked } from './helpers';

export interface TaskOperations {
  trigger: (task: ScheduledTask) => Promise<void>;
  pause: (task: ScheduledTask) => Promise<void>;
  resume: (task: ScheduledTask) => Promise<void>;
  edit: (task: ScheduledTask) => void;
  runs: (task: ScheduledTask) => void;
  archive: (task: ScheduledTask) => void;
  remove: (task: ScheduledTask) => void;
  cancelRun: (task: ScheduledTask, run: ScheduledTaskRun) => Promise<void>;
}

/**
 * Row and sheet actions. "Run now" and pause/resume are one click; the rest
 * sits in a menu so the list stays calm.
 */
export default function TaskActions({
  task,
  canManage,
  operations,
  variant,
}: {
  task: ScheduledTask;
  canManage: boolean;
  operations: TaskOperations;
  variant: 'row' | 'sheet';
}) {
  const { t } = useTranslation();
  const row = variant === 'row';
  const stop = (event: React.SyntheticEvent) => event.stopPropagation();
  const archived = task.status === 'archived';
  const canRun = canManage && !archived && task.status !== 'needs_rebind';
  const groupLocked = isSandboxGroupLocked(task);
  const editLocked = isSandboxEditLocked(task);

  const showMenu = row || task.owner_type !== 'workflow';

  if (!canManage)
    return row ? (
      <Button
        variant="ghost"
        size="icon"
        className="size-8"
        title={t('schedules.runs')}
        aria-label={t('schedules.runs')}
        onClick={(event) => {
          stop(event);
          operations.runs(task);
        }}
      >
        <History className="size-4" />
      </Button>
    ) : null;

  const pauseOrResume =
    task.status === 'active' ? (
      <Button
        variant={row ? 'ghost' : 'outline'}
        size={row ? 'icon' : 'sm'}
        className={row ? 'size-8' : undefined}
        title={t('schedules.pause')}
        aria-label={t('schedules.pause')}
        onClick={(event) => {
          stop(event);
          void operations.pause(task);
        }}
      >
        <Pause className="size-4" />
        {!row && (
          <span className="max-[440px]:sr-only">{t('schedules.pause')}</span>
        )}
      </Button>
    ) : task.status === 'paused' || task.status === 'completed' ? (
      <Button
        variant={row ? 'ghost' : 'outline'}
        size={row ? 'icon' : 'sm'}
        className={row ? 'size-8' : undefined}
        title={t('schedules.resume')}
        aria-label={t('schedules.resume')}
        disabled={groupLocked}
        onClick={(event) => {
          stop(event);
          void operations.resume(task);
        }}
      >
        {task.status === 'completed' ? (
          <RotateCcw className="size-4" />
        ) : (
          <Play className="size-4" />
        )}
        {!row && (
          <span className="max-[440px]:sr-only">{t('schedules.resume')}</span>
        )}
      </Button>
    ) : null;

  return (
    <div
      className={
        row
          ? 'flex items-center'
          : 'mb-5 flex flex-wrap items-center gap-1.5 sm:gap-2'
      }
      onClick={stop}
    >
      {canRun && (
        <Button
          variant={row ? 'ghost' : 'default'}
          size={row ? 'icon' : 'sm'}
          className={row ? 'size-8' : undefined}
          title={t('schedules.trigger')}
          aria-label={t('schedules.trigger')}
          disabled={groupLocked}
          onClick={() => void operations.trigger(task)}
        >
          <Zap className="size-4" />
          {!row && t('schedules.trigger')}
        </Button>
      )}
      {pauseOrResume}
      {!row && !archived && (
        <Button
          variant="outline"
          size="sm"
          disabled={editLocked}
          title={t('common.edit')}
          onClick={() => operations.edit(task)}
        >
          <Pencil className="size-4" />
          <span className="max-[440px]:sr-only">{t('common.edit')}</span>
        </Button>
      )}
      {showMenu && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              variant="ghost"
              size="icon"
              className="size-8"
              title={t('schedules.more')}
              aria-label={t('schedules.more')}
            >
              <MoreHorizontal className="size-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" onClick={stop}>
            {row && !archived && (
              <DropdownMenuItem
                disabled={editLocked}
                onSelect={() => operations.edit(task)}
              >
                <Pencil className="size-4" />
                {t('common.edit')}
              </DropdownMenuItem>
            )}
            {row && (
              <DropdownMenuItem onSelect={() => operations.runs(task)}>
                <History className="size-4" />
                {t('schedules.runs')}
              </DropdownMenuItem>
            )}
            {!archived && task.owner_type !== 'workflow' && (
              <DropdownMenuItem onSelect={() => operations.archive(task)}>
                <Archive className="size-4" />
                {t('schedules.archive')}
              </DropdownMenuItem>
            )}
            {/* A workflow's start step owns its task: remove the step instead. */}
            {task.owner_type !== 'workflow' && (
              <>
                {(row || !archived) && <DropdownMenuSeparator />}
                <DropdownMenuItem
                  variant="destructive"
                  onSelect={() => operations.remove(task)}
                >
                  <Trash2 className="size-4" />
                  {t('common.delete')}
                </DropdownMenuItem>
              </>
            )}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );
}
