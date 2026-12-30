import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle } from 'lucide-react';
import { Input } from '@/components/ui/input';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { cn } from '@/lib/utils';
import { backendClient } from '@/app/infra/http';
import {
  WEEKDAY_ORDER,
  cadencePayload,
  formatDateTime,
  previewForDisplay,
  type Cadence,
  type Frequency,
} from './helpers';
import { Choice, Field, TimezonePicker } from './parts';

const FREQUENCIES: Frequency[] = [
  'daily',
  'weekly',
  'interval',
  'once',
  'cron',
];
const ON = 'data-[state=on]:border-ring';

/**
 * "When" for a schedule, shared by the schedules page and the workflow
 * canvas's schedule start so both read and write cadence the same way.
 */
export default function CadenceFields({
  value,
  onChange,
  timezone = 'picker',
  narrow = false,
  idPrefix = 'schedule',
  preview: toPreview = cadencePayload,
  disabled = false,
}: {
  value: Cadence;
  onChange: (patch: Partial<Cadence>) => void;
  /** `picker` edits `value.timezone`; a string is shown as a fixed hint. */
  timezone?: 'picker' | { hint: string };
  /** Single-column layout for side panels. */
  narrow?: boolean;
  idPrefix?: string;
  /** Request body for the preview; null skips it. */
  preview?: (value: Cadence) => Record<string, unknown> | null;
  disabled?: boolean;
}) {
  const { t } = useTranslation();
  const [runs, setRuns] = useState<string[]>([]);
  const [warning, setWarning] = useState<string | null>(null);
  const [invalid, setInvalid] = useState(false);

  const body = useMemo(() => {
    const payload = toPreview(value);
    return payload ? JSON.stringify(payload) : null;
  }, [toPreview, value]);

  useEffect(() => {
    if (!body) {
      setRuns([]);
      setWarning(null);
      setInvalid(false);
      return;
    }
    const timer = window.setTimeout(() => {
      backendClient
        .previewSchedule({ ...JSON.parse(body), count: 3 })
        .then((result) => {
          const display = previewForDisplay(result);
          setRuns(display.nextRuns);
          setWarning(display.warning);
          setInvalid(false);
        })
        .catch(() => {
          setRuns([]);
          setWarning(null);
          setInvalid(true);
        });
    }, 350);
    return () => window.clearTimeout(timer);
  }, [body]);

  const id = (name: string) => `${idPrefix}-${name}`;

  return (
    <div className="@container/cadence grid min-w-0 grid-cols-1 gap-4">
      <ToggleGroup
        type="single"
        variant="outline"
        value={value.frequency}
        disabled={disabled}
        onValueChange={(next) =>
          next && onChange({ frequency: next as Frequency })
        }
        className="grid w-full min-w-0 grid-cols-5 items-stretch"
        aria-label={t('schedules.frequency')}
      >
        {FREQUENCIES.map((item) => (
          <ToggleGroupItem
            key={item}
            value={item}
            className={cn(
              'h-auto min-h-10 px-1 py-1 text-xs whitespace-normal wrap-anywhere',
              !narrow && '@md/cadence:px-2 @md/cadence:text-sm',
              ON,
            )}
          >
            {t(`schedules.frequencies.${item}`)}
          </ToggleGroupItem>
        ))}
      </ToggleGroup>

      {value.frequency === 'weekly' && (
        <Field label={t('schedules.onDays')}>
          <ToggleGroup
            type="multiple"
            variant="outline"
            disabled={disabled}
            value={value.weekdays.map(String)}
            onValueChange={(values) =>
              onChange({
                weekdays: WEEKDAY_ORDER.filter((day) =>
                  values.includes(String(day)),
                ),
              })
            }
            className="grid w-full min-w-0 grid-cols-7 items-stretch"
            aria-label={t('schedules.onDays')}
          >
            {WEEKDAY_ORDER.map((day) => (
              <ToggleGroupItem
                key={day}
                value={String(day)}
                className={cn(
                  'h-auto min-h-10 px-0 py-1 text-xs whitespace-normal wrap-anywhere',
                  !narrow && '@md/cadence:text-sm',
                  ON,
                )}
              >
                {t(`schedules.weekdayShort.${day}`)}
              </ToggleGroupItem>
            ))}
          </ToggleGroup>
        </Field>
      )}

      <div
        className={cn(
          'grid min-w-0 grid-cols-1 gap-4',
          !narrow && '@md/cadence:grid-cols-2',
        )}
      >
        {(value.frequency === 'daily' || value.frequency === 'weekly') && (
          <Field label={t('schedules.atTime')} htmlFor={id('time')}>
            <Input
              id={id('time')}
              type="time"
              disabled={disabled}
              value={value.time}
              onChange={(event) => onChange({ time: event.target.value })}
            />
          </Field>
        )}
        {value.frequency === 'interval' && (
          <Field label={t('schedules.every')}>
            <div className="flex gap-2">
              <Input
                type="number"
                min={1}
                disabled={disabled}
                aria-label={t('schedules.every')}
                value={value.interval_value}
                onChange={(event) =>
                  onChange({ interval_value: event.target.value })
                }
              />
              <Choice
                className="w-28 shrink-0"
                label={t('schedules.unit')}
                disabled={disabled}
                value={value.interval_unit}
                onChange={(unit) =>
                  onChange({ interval_unit: unit as Cadence['interval_unit'] })
                }
                options={[
                  { value: 'minutes', label: t('schedules.units.minutes') },
                  { value: 'hours', label: t('schedules.units.hours') },
                ]}
              />
            </div>
          </Field>
        )}
        {value.frequency === 'once' && (
          <Field label={t('schedules.runAt')} htmlFor={id('run-at')}>
            <Input
              id={id('run-at')}
              type="datetime-local"
              disabled={disabled}
              value={value.run_at}
              onChange={(event) => onChange({ run_at: event.target.value })}
            />
          </Field>
        )}
        {value.frequency === 'cron' && (
          <Field
            label={t('schedules.cron')}
            htmlFor={id('cron')}
            hint={t('schedules.cronHint')}
          >
            <Input
              id={id('cron')}
              className="font-mono"
              disabled={disabled}
              value={value.cron_expression}
              placeholder="0 9 * * 1-5"
              onChange={(event) =>
                onChange({ cron_expression: event.target.value })
              }
            />
          </Field>
        )}
        {timezone === 'picker' && (
          <Field label={t('schedules.timezone')}>
            <TimezonePicker
              value={value.timezone}
              disabled={disabled}
              onChange={(zone) => onChange({ timezone: zone })}
            />
          </Field>
        )}
      </div>

      {body && (
        <div
          className="rounded-(--lb-radius-card) bg-muted p-4"
          data-testid="schedule-preview"
        >
          <div className="mb-1.5 text-xs font-medium text-muted-foreground">
            {t('schedules.preview')}
          </div>
          {warning && (
            <div className="mb-2 flex items-center gap-2 text-xs text-amber-700 dark:text-amber-400">
              <AlertTriangle className="size-3.5" />
              {warning}
            </div>
          )}
          {runs.length ? (
            <ul className="grid gap-1 text-sm tabular-nums">
              {runs.map((run) => (
                <li key={run}>{formatDateTime(run, value.timezone)}</li>
              ))}
            </ul>
          ) : (
            <p className="text-sm text-muted-foreground">
              {invalid
                ? t('schedules.previewInvalid')
                : t('schedules.noPreview')}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
