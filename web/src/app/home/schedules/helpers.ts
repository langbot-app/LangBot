import type {
  AgentActionSpec,
  RecentRun,
  ScheduleActionType,
  ScheduledTask,
  ScheduledTaskRun,
  SchedulePreview,
  ScheduleType,
} from '@/app/infra/entities/schedule';

import { uiLocale } from '@/i18n/locale';
type Translate = (key: string, options?: Record<string, unknown>) => string;

/** How the editor asks "when": what people say, mapped to cron/interval/once. */
export type Frequency = 'daily' | 'weekly' | 'interval' | 'once' | 'cron';
export type IntervalUnit = 'minutes' | 'hours';

/** The "when" part of a schedule, edited by CadenceFields. */
export type Cadence = Pick<
  ScheduleDraft,
  | 'frequency'
  | 'time'
  | 'weekdays'
  | 'interval_value'
  | 'interval_unit'
  | 'run_at'
  | 'cron_expression'
  | 'timezone'
>;

export interface ScheduleDraft {
  name: string;
  description: string;
  frequency: Frequency;
  /** HH:MM for daily and weekly. */
  time: string;
  /** Cron weekdays (0 = Sunday) for weekly. */
  weekdays: number[];
  interval_value: string;
  interval_unit: IntervalUnit;
  run_at: string;
  cron_expression: string;
  timezone: string;
  /**
   * conversation: the bot acts in a chat; bot_message: a fixed message;
   * agent: an Agent runs in the background and sends nothing.
   */
  action_type: 'conversation' | 'bot_message' | 'agent';
  /** conversation: the bot's route decides, or one chosen Agent. */
  processor_mode: 'route' | 'agent';
  agent_uuid: string;
  sandbox_group: string;
  /** The task (conversation instruction or background Agent prompt). */
  prompt_template: string;
  /** The Agent may decide not to speak this time. */
  allow_skip: boolean;
  bot_uuid: string;
  target_type: string;
  target_id: string;
  message: string;
  timeout_minutes: string;
  max_attempts: string;
  catch_up: boolean;
}

export const WEEKDAY_ORDER = [1, 2, 3, 4, 5, 6, 0];

export function localTimezone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}

export function emptyDraft(): ScheduleDraft {
  return {
    name: '',
    description: '',
    frequency: 'daily',
    time: '09:00',
    weekdays: [1, 2, 3, 4, 5],
    interval_value: '1',
    interval_unit: 'hours',
    run_at: '',
    cron_expression: '0 9 * * *',
    timezone: localTimezone(),
    action_type: 'conversation',
    processor_mode: 'route',
    agent_uuid: '',
    sandbox_group: '',
    prompt_template: '',
    allow_skip: true,
    bot_uuid: '',
    target_type: 'group',
    target_id: '',
    message: '',
    timeout_minutes: '5',
    max_attempts: '0',
    catch_up: false,
  };
}

const pad = (value: number | string) => String(value).padStart(2, '0');

/** Expand a cron weekday field such as `1-5` or `1,3,5` (0/7 = Sunday). */
function parseWeekdays(field: string): number[] | null {
  const days = new Set<number>();
  for (const part of field.split(',')) {
    const range = /^(\d)(?:-(\d))?$/.exec(part);
    if (!range) return null;
    const start = Number(range[1]);
    const end = range[2] === undefined ? start : Number(range[2]);
    if (start > 7 || end > 7 || end < start) return null;
    for (let day = start; day <= end; day += 1) days.add(day % 7);
  }
  return WEEKDAY_ORDER.filter((day) => days.has(day));
}

/** Compact cron weekday field: consecutive days become ranges. */
function weekdayField(days: number[]): string {
  const sorted = [...new Set(days)].sort((a, b) => a - b);
  const parts: string[] = [];
  for (let index = 0; index < sorted.length;) {
    let end = index;
    while (end + 1 < sorted.length && sorted[end + 1] === sorted[end] + 1)
      end += 1;
    parts.push(
      end - index >= 2
        ? `${sorted[index]}-${sorted[end]}`
        : sorted.slice(index, end + 1).join(','),
    );
    index = end + 1;
  }
  return parts.join(',');
}

interface CronShape {
  frequency: 'daily' | 'weekly';
  time: string;
  weekdays: number[];
}

/** Recognize the cron expressions the friendly builder writes. */
export function cronShape(expression?: string | null): CronShape | null {
  const fields = (expression || '').trim().split(/\s+/);
  if (fields.length !== 5) return null;
  const [minute, hour, day, month, weekday] = fields;
  if (!/^\d{1,2}$/.test(minute) || !/^\d{1,2}$/.test(hour)) return null;
  if (Number(minute) > 59 || Number(hour) > 23) return null;
  if (day !== '*' || month !== '*') return null;
  const time = `${pad(hour)}:${pad(minute)}`;
  if (weekday === '*')
    return { frequency: 'daily', time, weekdays: [...WEEKDAY_ORDER] };
  const weekdays = parseWeekdays(weekday);
  return weekdays && weekdays.length
    ? { frequency: 'weekly', time, weekdays }
    : null;
}

export function draftCron(draft: Cadence): string {
  const [hour = '9', minute = '0'] = draft.time.split(':');
  const prefix = `${Number(minute) || 0} ${Number(hour) || 0} * *`;
  if (draft.frequency === 'daily') return `${prefix} *`;
  if (draft.frequency === 'weekly')
    return `${prefix} ${weekdayField(draft.weekdays) || '*'}`;
  return draft.cron_expression.trim();
}

export function draftIntervalSeconds(draft: Cadence): number {
  const value = Math.max(1, Math.floor(Number(draft.interval_value) || 0));
  return value * (draft.interval_unit === 'hours' ? 3600 : 60);
}

/**
 * Parse a server timestamp. The scheduler stores UTC without an offset
 * (`2026-12-01T09:00:00`); a browser would read that as local time.
 */
export function serverDate(value?: string | null): Date | null {
  if (!value) return null;
  const zoned = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value) ? value : `${value}Z`;
  const date = new Date(zoned);
  return Number.isNaN(date.valueOf()) ? null : date;
}

function zoneParts(date: Date, timeZone: string): Record<string, number> {
  let format: Intl.DateTimeFormat;
  try {
    format = new Intl.DateTimeFormat('en-US', {
      timeZone,
      hourCycle: 'h23',
      year: 'numeric',
      month: 'numeric',
      day: 'numeric',
      hour: 'numeric',
      minute: 'numeric',
      second: 'numeric',
    });
  } catch {
    return zoneParts(date, 'UTC');
  }
  return Object.fromEntries(
    format
      .formatToParts(date)
      .filter((part) => part.type !== 'literal')
      .map((part) => [part.type, Number(part.value)]),
  );
}

/** `datetime-local` value: the wall clock of an instant in `timeZone`. */
export function zonedWallTime(
  value: string | null | undefined,
  timeZone: string,
): string {
  const date = serverDate(value);
  if (!date) return '';
  const p = zoneParts(date, timeZone);
  return `${p.year}-${pad(p.month)}-${pad(p.day)}T${pad(p.hour)}:${pad(p.minute)}`;
}

/** The instant (ISO, UTC) at which `timeZone` reads the wall clock `wall`. */
export function wallTimeToIso(
  wall: string,
  timeZone: string,
): string | undefined {
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(wall || '');
  if (!match) return undefined;
  const [, y, mo, d, h, mi] = match.map(Number);
  const target = Date.UTC(y, mo - 1, d, h, mi);
  let guess = target;
  // Two passes settle the offset, including across DST changes.
  for (let pass = 0; pass < 2; pass += 1) {
    const p = zoneParts(new Date(guess), timeZone);
    const shown = Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute);
    guess += target - shown;
  }
  return new Date(guess).toISOString();
}

function messageText(chain: unknown): string {
  const items = Array.isArray(chain) ? chain : chain ? [chain] : [];
  return items
    .map((item) =>
      item && typeof item === 'object' && 'text' in item
        ? String((item as { text?: unknown }).text ?? '')
        : '',
    )
    .join('');
}

function actionDraft(
  type: ScheduleActionType,
  action: Record<string, any>,
  delivery: Record<string, any>,
): Pick<
  ScheduleDraft,
  | 'action_type'
  | 'processor_mode'
  | 'agent_uuid'
  | 'prompt_template'
  | 'allow_skip'
> {
  if (type === 'bot_message')
    return {
      action_type: 'bot_message',
      processor_mode: 'route',
      agent_uuid: '',
      prompt_template: '',
      allow_skip: true,
    };
  if (type === 'conversation') {
    const processor = action.processor || {};
    return {
      action_type: 'conversation',
      processor_mode: processor.mode === 'agent' ? 'agent' : 'route',
      agent_uuid: processor.agent_uuid || '',
      prompt_template: action.instruction || '',
      allow_skip: action.allow_skip !== false,
    };
  }
  // Older Agent tasks that delivered to a chat now run as "this Agent, in
  // that chat"; editing saves them in that form.
  const delivered = delivery.mode === 'bot_target';
  return {
    action_type: delivered ? 'conversation' : 'agent',
    processor_mode: 'agent',
    agent_uuid: action.agent_uuid || '',
    prompt_template: action.prompt_template || '',
    allow_skip: delivery.condition !== 'always',
  };
}

export function draftFromTask(task?: ScheduledTask | null): ScheduleDraft {
  const draft = emptyDraft();
  if (!task) return draft;
  const action = (task.action_spec || {}) as Record<string, any>;
  const delivery = action.response_delivery || {};
  const target = action.target || delivery.target || {};
  const shape =
    task.schedule_type === 'cron' ? cronShape(task.cron_expression) : null;
  const seconds = task.interval_seconds || 3600;
  const retry = (task.retry_policy_json || {}) as { max_attempts?: number };
  return {
    ...draft,
    name: task.name,
    description: task.description || '',
    frequency:
      task.schedule_type === 'interval'
        ? 'interval'
        : task.schedule_type === 'once'
          ? 'once'
          : shape?.frequency || 'cron',
    time: shape?.time || draft.time,
    weekdays: shape?.frequency === 'weekly' ? shape.weekdays : draft.weekdays,
    interval_value: String(
      seconds % 3600 === 0 ? seconds / 3600 : Math.round(seconds / 60),
    ),
    interval_unit: seconds % 3600 === 0 ? 'hours' : 'minutes',
    run_at: zonedWallTime(task.run_at, task.timezone || 'UTC'),
    cron_expression: task.cron_expression || draft.cron_expression,
    timezone: task.timezone || 'UTC',
    ...actionDraft(task.action_type, action, delivery),
    sandbox_group:
      task.action_type === 'agent' &&
      task.can_edit_sandbox_group === true &&
      delivery.mode !== 'bot_target' &&
      typeof action.sandbox_group === 'string'
        ? action.sandbox_group
        : '',
    bot_uuid: action.bot_uuid || delivery.bot_uuid || '',
    target_type: target.target_type || 'group',
    target_id: target.target_id || '',
    message: messageText(action.message_chain),
    timeout_minutes: String(
      Math.max(1, Math.round((task.timeout_seconds || 300) / 60)),
    ),
    max_attempts: String(retry.max_attempts ?? 0),
    catch_up: task.misfire_policy === 'fire_once',
  };
}

/** Actions the editor shows read-only; editing keeps them exactly. */
export const PRESERVED_ACTION_TYPES: ScheduleActionType[] = [
  'plugin_handler',
  'workflow',
  'box_script',
];

/** Only the creator with runtime access can edit or start grouped tasks. */
export function isSandboxGroupLocked(task: ScheduledTask): boolean {
  const action = task.action_spec as Record<string, unknown>;
  return !!action?.sandbox_group && task.can_edit_sandbox_group !== true;
}

/** An explicit plugin scope can only be edited by its creating plugin. */
export function isSandboxEditLocked(task: ScheduledTask): boolean {
  const action = task.action_spec as Record<string, unknown>;
  return !!action?.sandbox_scope || isSandboxGroupLocked(task);
}

/** Whether only the time can be edited: the action belongs to its creator. */
export function keepsAction(task: ScheduledTask): boolean {
  return (
    task.owner_type === 'conversation' ||
    (task.action_type === 'agent' &&
      (task.owner_type === 'plugin' || isSandboxEditLocked(task))) ||
    PRESERVED_ACTION_TYPES.includes(task.action_type)
  );
}

/** The cadence part of a request body for create, update and preview. */
type ScheduleTiming = Pick<
  ScheduledTask,
  | 'schedule_type'
  | 'cron_expression'
  | 'interval_seconds'
  | 'run_at'
  | 'timezone'
>;

export function cadencePayload(draft: Cadence): ScheduleTiming {
  const timezone = draft.timezone || 'UTC';
  if (draft.frequency === 'interval')
    return {
      schedule_type: 'interval',
      interval_seconds: draftIntervalSeconds(draft),
      timezone,
    };
  if (draft.frequency === 'once') {
    const runAt = wallTimeToIso(draft.run_at, timezone);
    return {
      schedule_type: 'once',
      timezone,
      ...(runAt ? { run_at: runAt } : {}),
    };
  }
  return { schedule_type: 'cron', cron_expression: draftCron(draft), timezone };
}

function actionPayload(
  draft: ScheduleDraft,
  existing?: ScheduledTask,
): Record<string, unknown> {
  const action_type = draft.action_type;

  const target = {
    target_type: draft.target_type,
    target_id: draft.target_id.trim(),
  };
  if (draft.action_type === 'conversation') {
    return {
      action_type,
      action_spec: {
        type: 'conversation',
        bot_uuid: draft.bot_uuid,
        target,
        processor:
          draft.processor_mode === 'agent'
            ? { mode: 'agent', agent_uuid: draft.agent_uuid }
            : { mode: 'route' },
        instruction: draft.prompt_template,
        allow_skip: draft.allow_skip,
      },
    };
  }
  if (draft.action_type === 'agent') {
    const group = draft.sandbox_group.trim();
    // Changing the group must not reset an Agent's tool subset or attachments.
    const previous =
      existing?.action_type === 'agent'
        ? (existing.action_spec as AgentActionSpec)
        : undefined;
    const same =
      previous?.agent_uuid === draft.agent_uuid ? previous : undefined;
    return {
      action_type,
      action_spec: {
        type: 'agent',
        agent_uuid: draft.agent_uuid,
        prompt_template: draft.prompt_template,
        ...(same?.requested_tools && { requested_tools: same.requested_tools }),
        ...(same?.artifact_ids && { artifact_ids: same.artifact_ids }),
        ...(group ? { sandbox_group: group } : {}),
        conversation_mode: 'isolated',
        response_delivery: { mode: 'none', condition: 'always' },
      },
    };
  }
  return {
    action_type,
    action_spec: {
      type: 'bot_message',
      bot_uuid: draft.bot_uuid,
      target,
      message_chain: [{ type: 'Plain', text: draft.message }],
    },
  };
}

function definitionPayload(draft: ScheduleDraft, existing?: ScheduledTask) {
  return {
    ...cadencePayload(draft),
    timeout_seconds: Math.max(1, Number(draft.timeout_minutes) || 5) * 60,
    retry_policy: {
      max_attempts: Math.min(3, Math.max(0, Number(draft.max_attempts) || 0)),
    },
    misfire_policy: draft.catch_up ? 'fire_once' : 'skip',
    ...(existing && keepsAction(existing)
      ? {}
      : actionPayload(draft, existing)),
  };
}

export function buildSchedulePayload(
  draft: ScheduleDraft,
  existing?: ScheduledTask,
): Record<string, unknown> {
  const metadata = { name: draft.name.trim(), description: draft.description };
  // A workflow's start step owns its cadence and action.
  if (existing?.owner_type === 'workflow') return metadata;

  const definition = definitionPayload(draft, existing);
  if (!existing) return { ...metadata, ...definition };

  // The editor can display a rounded interval or a simplified action. Compare
  // with the initial form so untouched fields keep their stored values.
  const initial: Record<string, unknown> = definitionPayload(
    draftFromTask(existing),
    existing,
  );
  const changes = Object.entries(definition).filter(
    ([key, value]) => JSON.stringify(value) !== JSON.stringify(initial[key]),
  );
  return { ...metadata, ...Object.fromEntries(changes) };
}

export function cadenceProblem(draft: ScheduleDraft): string | null {
  if (draft.frequency === 'weekly' && !draft.weekdays.length)
    return 'schedules.errors.weekdays';
  if (draft.frequency === 'once') {
    const runAt = wallTimeToIso(draft.run_at, draft.timezone || 'UTC');
    if (!runAt || new Date(runAt) <= new Date())
      return 'schedules.errors.runAt';
  }
  if (draft.frequency === 'cron' && !draft.cron_expression.trim())
    return 'schedules.errors.cron';
  if (draft.frequency === 'interval' && draftIntervalSeconds(draft) < 60)
    return 'schedules.errors.interval';
  return null;
}

/** First problem that keeps the draft from being saved, as an i18n key. */
export function draftProblem(
  draft: ScheduleDraft,
  existing?: ScheduledTask | null,
): string | null {
  if (!draft.name.trim()) return 'schedules.errors.name';
  if (existing?.owner_type === 'workflow') return null;
  const changes = existing ? buildSchedulePayload(draft, existing) : null;
  if (
    changes &&
    Object.keys(changes).every((key) => key === 'name' || key === 'description')
  )
    return null;
  const when = cadenceProblem(draft);
  if (when) return when;
  if (existing && keepsAction(existing)) return null;
  const needsTarget = draft.action_type !== 'agent';
  const needsAgent =
    draft.action_type === 'agent' ||
    (draft.action_type === 'conversation' && draft.processor_mode === 'agent');
  if (needsTarget && !draft.bot_uuid) return 'schedules.errors.bot';
  if (needsTarget && !draft.target_id.trim()) return 'schedules.errors.target';
  if (needsAgent && !draft.agent_uuid) return 'schedules.errors.agent';
  if (
    draft.action_type === 'agent' &&
    draft.sandbox_group.trim() &&
    !/^[a-zA-Z0-9_.:-]{1,128}$/.test(draft.sandbox_group.trim())
  )
    return 'schedules.errors.sandboxGroup';
  if (draft.action_type === 'bot_message') {
    if (!draft.message.trim()) return 'schedules.errors.message';
  } else if (!draft.prompt_template.trim()) return 'schedules.errors.prompt';
  return null;
}

export function recentRunsForDisplay(task: ScheduledTask): RecentRun[] {
  return Array.isArray(task.recent_runs_json)
    ? task.recent_runs_json.slice(-5)
    : [];
}

function weekdayList(days: number[], t: Translate): string {
  const set = new Set(days);
  if (set.size === 7) return t('schedules.when.everyDay');
  if (set.size === 5 && [1, 2, 3, 4, 5].every((day) => set.has(day)))
    return t('schedules.when.weekdays');
  if (set.size === 2 && set.has(0) && set.has(6))
    return t('schedules.when.weekends');
  return WEEKDAY_ORDER.filter((day) => set.has(day))
    .map((day) => t(`schedules.weekdayShort.${day}`))
    .join(t('schedules.when.separator'));
}

export function formatDateTime(
  value?: string | null,
  timeZone?: string,
): string {
  if (!value) return '—';
  const date = serverDate(value);
  return !date
    ? value
    : date.toLocaleString(uiLocale(), {
        ...(timeZone ? { timeZone } : {}),
        year: 'numeric',
        month: 'numeric',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
      });
}

/** "Every day at 09:00", "Every 15 minutes", "Once · 4/1/2030, 12:00". */
export function scheduleDescription(
  task: ScheduleTiming,
  t?: Translate,
  timeZone?: string,
): string {
  if (!t) {
    if (task.schedule_type === 'cron') return task.cron_expression || '—';
    if (task.schedule_type === 'interval') {
      const seconds = task.interval_seconds || 0;
      if (seconds % 3600 === 0) return `Every ${seconds / 3600}h`;
      if (seconds % 60 === 0) return `Every ${seconds / 60}m`;
      return `Every ${seconds}s`;
    }
    return task.run_at
      ? `Once · ${serverDate(task.run_at)?.toLocaleString(uiLocale())}`
      : 'Once';
  }
  if (task.schedule_type === 'interval') {
    const seconds = task.interval_seconds || 0;
    if (seconds === 3600) return t('schedules.when.everyHour');
    if (seconds === 60) return t('schedules.when.everyMinute');
    return seconds % 3600 === 0
      ? t('schedules.when.everyHours', { count: seconds / 3600 })
      : t('schedules.when.everyMinutes', { count: Math.round(seconds / 60) });
  }
  if (task.schedule_type === 'once')
    return t('schedules.when.once', {
      time: formatDateTime(task.run_at, timeZone),
    });
  const shape = cronShape(task.cron_expression);
  const monthly = /^(\d{1,2}) (\d{1,2}) (\d{1,2}) \* \*$/.exec(
    (task.cron_expression || '').trim(),
  );
  if (!shape && monthly)
    return t('schedules.when.monthly', {
      day: Number(monthly[3]),
      time: `${pad(monthly[2])}:${pad(monthly[1])}`,
    });
  if (!shape)
    return t('schedules.when.cron', {
      expression: task.cron_expression || '—',
    });
  return t('schedules.when.at', {
    days: weekdayList(shape.weekdays, t),
    time: shape.time,
  });
}

/** "in 5 minutes" / "3 hours ago" in the UI language. */
export function relativeTime(
  value: string | null | undefined,
  language: string,
): string {
  const date = serverDate(value);
  if (!date) return '';
  const seconds = Math.round((date.valueOf() - Date.now()) / 1000);
  const format = new Intl.RelativeTimeFormat(language, { numeric: 'auto' });
  const steps: Array<[Intl.RelativeTimeFormatUnit, number]> = [
    ['day', 86400],
    ['hour', 3600],
    ['minute', 60],
  ];
  for (const [unit, size] of steps)
    if (Math.abs(seconds) >= size)
      return format.format(Math.round(seconds / size), unit);
  return format.format(seconds, 'second');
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

/** Known machine reasons get a sentence; unknown ones are shown as-is. */
export const KNOWN_REASONS = [
  'agent_skipped',
  'quiet_hours',
  'reminder_expired',
  'agent_sent',
  'no_route',
  'route_processor_unsupported',
  'session_banned',
  'outbound_blocked',
  'bot_not_running',
  'processor_not_found',
  'agent_execution_failed',
  'execution_binding_unavailable',
  'bot_not_found',
  'bot_disabled',
  'agent_not_found',
  'workspace_concurrency_limit',
  'task_concurrency_limit',
  'circuit_open',
  'misfire_grace_exceeded',
  'user_cancelled',
  'runner_cancelled',
  'host_lease_expired',
  'host_shutdown',
  'timeout',
  'executor_error',
  'executor_unavailable',
  'delivery_failed',
  'task_not_active',
  'invalid_action_spec',
  'workflow_delivery_failed',
  'sandbox_scope_denied',
];

export function runReason(
  run: Pick<ScheduledTaskRun, 'status_reason' | 'error_message'>,
  t: Translate,
): string | null {
  const reason = run.status_reason || '';
  if (KNOWN_REASONS.includes(reason)) return t(`schedules.reasons.${reason}`);
  return reason || run.error_message || null;
}

/**
 * The chat a monitoring session belongs to: `group_x`, `person_x`, or a
 * group member's session `groupmember_<len(group)>_<group>_<sender>`.
 */
export function sessionTarget(
  sessionId: string,
): { target_type: 'group' | 'person'; target_id: string } | null {
  const member = /^groupmember_(\d+)_/.exec(sessionId);
  if (member) {
    const length = Number(member[1]);
    const id = sessionId.slice(member[0].length, member[0].length + length);
    return id.length === length
      ? { target_type: 'group', target_id: id }
      : null;
  }
  const plain = /^(group|person)_(.+)$/.exec(sessionId);
  return plain
    ? { target_type: plain[1] as 'group' | 'person', target_id: plain[2] }
    : null;
}
