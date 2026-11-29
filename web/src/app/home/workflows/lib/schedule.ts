import type { TFunction } from 'i18next';

type Row = Record<string, unknown>;

const str = (value: unknown) => (typeof value === 'string' ? value : '');

export type ScheduleMode = 'daily' | 'weekly' | 'interval' | 'cron';

export function scheduleMode(trigger: Row): ScheduleMode {
  if (trigger.every) return 'interval';
  const cron = str(trigger.cron);
  if (/^\d{1,2} \d{1,2} \* \* \*$/.test(cron)) return 'daily';
  if (/^\d{1,2} \d{1,2} \* \* \d$/.test(cron)) return 'weekly';
  return 'cron';
}

export function cronTime(cron: string) {
  const [minute = '0', hour = '8'] = cron.split(' ');
  return `${hour.padStart(2, '0')}:${minute.padStart(2, '0')}`;
}

export function scheduleSummary(trigger: Row, t: TFunction): string {
  const mode = scheduleMode(trigger);
  const cron = str(trigger.cron);
  if (mode === 'interval')
    return t('workflows.triggers.summary.every', {
      count: Number(trigger.every),
    });
  if (mode === 'daily')
    return t('workflows.triggers.summary.daily', { time: cronTime(cron) });
  if (mode === 'weekly')
    return t('workflows.triggers.summary.weekly', {
      day: t(`workflows.triggers.weekdays.${cron.split(' ')[4]}`),
      time: cronTime(cron),
    });
  return cron || t('workflows.triggers.kinds.schedule');
}
