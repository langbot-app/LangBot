import type {
  RecentRun,
  ScheduledTask,
  ScheduledTaskRun,
  SchedulePreview,
  ScheduleType,
} from '@/app/infra/entities/schedule';

export function recentRunsForDisplay(task: ScheduledTask): RecentRun[] {
  return Array.isArray(task.recent_runs_json)
    ? task.recent_runs_json.slice(-5)
    : [];
}

export function scheduleDescription(
  task: Pick<
    ScheduledTask,
    | 'schedule_type'
    | 'cron_expression'
    | 'interval_seconds'
    | 'run_at'
    | 'timezone'
  >,
): string {
  if (task.schedule_type === 'cron') return task.cron_expression || '—';
  if (task.schedule_type === 'interval') {
    const seconds = task.interval_seconds || 0;
    if (seconds % 3600 === 0) return `Every ${seconds / 3600}h`;
    if (seconds % 60 === 0) return `Every ${seconds / 60}m`;
    return `Every ${seconds}s`;
  }
  return task.run_at
    ? `Once · ${new Date(task.run_at).toLocaleString()}`
    : 'Once';
}

export function scheduleTypeForPreview(type: ScheduleType): string {
  return type;
}

export function previewForDisplay(preview: SchedulePreview | null): {
  nextRuns: string[];
  warning: string | null;
} {
  return {
    nextRuns: preview?.next_runs ?? [],
    warning: preview?.warning ?? null,
  };
}

export function targetsForDisplay(
  run: Pick<ScheduledTaskRun, 'targets'>,
): NonNullable<ScheduledTaskRun['targets']> {
  return run.targets ?? [];
}
