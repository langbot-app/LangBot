import type { TFunction } from 'i18next';
import {
  cadencePayload,
  cronShape,
  draftCron,
  emptyDraft,
  scheduleDescription,
  type Cadence,
} from '@/app/home/schedules/helpers';

type Row = Record<string, unknown>;

const str = (value: unknown) => (typeof value === 'string' ? value : '');

/** Workflow intervals are minute-of-day multiples, at most a day. */
const MAX_EVERY = 1440;

/** How a schedule start's trigger reads in the shared cadence editor. */
export function triggerCadence(trigger: Row, timezone: string): Cadence {
  const base = emptyDraft();
  const cadence: Cadence = {
    frequency: 'daily',
    time: base.time,
    weekdays: base.weekdays,
    interval_value: '1',
    interval_unit: 'hours',
    run_at: '',
    cron_expression: str(trigger.cron) || '0 8 * * *',
    timezone,
  };
  if (str(trigger.run_at)) {
    return {
      ...cadence,
      frequency: 'once',
      run_at: str(trigger.run_at).slice(0, 16),
    };
  }
  if (trigger.every) {
    const every = Number(trigger.every);
    return every % 60 === 0
      ? {
          ...cadence,
          frequency: 'interval',
          interval_value: String(every / 60),
          interval_unit: 'hours',
        }
      : {
          ...cadence,
          frequency: 'interval',
          interval_value: String(every),
          interval_unit: 'minutes',
        };
  }
  const shape = cronShape(str(trigger.cron));
  if (!shape) return { ...cadence, frequency: 'cron' };
  return {
    ...cadence,
    frequency: shape.frequency,
    time: shape.time,
    weekdays: shape.frequency === 'weekly' ? shape.weekdays : base.weekdays,
  };
}

function everyMinutes(cadence: Cadence): number {
  const value = Math.max(1, Math.floor(Number(cadence.interval_value) || 0));
  return Math.min(
    MAX_EVERY,
    value * (cadence.interval_unit === 'hours' ? 60 : 1),
  );
}

/** The trigger fields a cadence writes; the other forms are cleared. */
export function cadenceTrigger(cadence: Cadence): Row {
  if (cadence.frequency === 'once')
    return { run_at: cadence.run_at, every: undefined, cron: undefined };
  if (cadence.frequency === 'interval')
    return { every: everyMinutes(cadence), cron: undefined, run_at: undefined };
  return { cron: draftCron(cadence), every: undefined, run_at: undefined };
}

/** Same rule as the backend's every_as_cron: exact cron or none. */
export function everyAsCron(every: number): string | null {
  if (every === 1) return '* * * * *';
  if (60 % every === 0)
    return every === 60 ? '0 * * * *' : `*/${every} * * * *`;
  if (every % 60 === 0) {
    const hours = every / 60;
    return hours >= 24 ? '0 0 * * *' : `0 */${hours} * * *`;
  }
  return null;
}

/** Preview request for a start; workflow intervals preview as their cron. */
export function triggerPreview(cadence: Cadence): Row | null {
  if (cadence.frequency !== 'interval') return cadencePayload(cadence);
  const cron = everyAsCron(everyMinutes(cadence));
  return cron
    ? {
        schedule_type: 'cron',
        cron_expression: cron,
        timezone: cadence.timezone,
      }
    : null;
}

export function scheduleSummary(trigger: Row, t: TFunction): string {
  const runAt = str(trigger.run_at);
  if (runAt)
    return t('schedules.when.once', {
      time: runAt.slice(0, 16).replace('T', ' '),
    });
  if (trigger.every) {
    const every = Number(trigger.every);
    return scheduleDescription(
      { schedule_type: 'interval', interval_seconds: every * 60, timezone: '' },
      t as never,
    );
  }
  const cron = str(trigger.cron);
  if (!cron) return t('workflows.triggers.kinds.schedule');
  return scheduleDescription(
    { schedule_type: 'cron', cron_expression: cron, timezone: '' },
    t as never,
  );
}
