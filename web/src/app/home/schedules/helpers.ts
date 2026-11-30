import type {
  RecentRun,
  ScheduleActionType,
  ScheduledTask,
  ScheduledTaskRun,
  SchedulePreview,
  ScheduleType,
} from '@/app/infra/entities/schedule';

export interface ScheduleDraft {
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
}

type ExistingScheduleForEdit = Pick<
  ScheduledTask,
  | 'owner_type'
  | 'owner_ref'
  | 'owner_key'
  | 'owner_plugin_id'
  | 'action_type'
  | 'action_spec'
>;

const PRESERVED_ACTION_TYPES: ScheduleActionType[] = [
  'plugin_handler',
  'workflow',
  'box_script',
];

function validIsoDate(value: string): string | undefined {
  if (!value) return undefined;
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? undefined : date.toISOString();
}

export function buildSchedulePayload(
  draft: ScheduleDraft,
  existing?: ExistingScheduleForEdit,
): Record<string, unknown> {
  const schedule: Record<string, unknown> = {
    name: draft.name.trim(),
    description: draft.description,
  };

  if (existing?.owner_type === 'workflow') return schedule;

  if (!existing) schedule.owner_type = 'user';
  if (draft.schedule_type === 'cron') {
    schedule.schedule_type = draft.schedule_type;
    schedule.cron_expression = draft.cron_expression;
    schedule.timezone = draft.timezone;
  } else if (draft.schedule_type === 'interval') {
    schedule.schedule_type = draft.schedule_type;
    schedule.interval_seconds = Number(draft.interval_seconds);
    schedule.timezone = draft.timezone;
  } else {
    schedule.schedule_type = draft.schedule_type;
    schedule.timezone = draft.timezone;
    const runAt = validIsoDate(draft.run_at);
    if (runAt) schedule.run_at = runAt;
  }

  if (existing && PRESERVED_ACTION_TYPES.includes(existing.action_type)) {
    schedule.action_type = existing.action_type;
    schedule.action_spec = existing.action_spec;
    return schedule;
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
