import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Bot,
  Check,
  ChevronsUpDown,
  MessageSquareText,
  MessagesSquare,
  Puzzle,
  SquareTerminal,
  Waypoints,
  type LucideIcon,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { cn } from '@/lib/utils';
import type {
  ScheduleActionType,
  ScheduledTask,
} from '@/app/infra/entities/schedule';
import { formatDateTime, localTimezone, recentRunsForDisplay } from './helpers';

export const ACTION_ICONS: Record<ScheduleActionType, LucideIcon> = {
  conversation: MessagesSquare,
  agent: Bot,
  bot_message: MessageSquareText,
  workflow: Waypoints,
  plugin_handler: Puzzle,
  box_script: SquareTerminal,
};

export function ActionTile({
  type,
  className,
}: {
  type: ScheduleActionType;
  className?: string;
}) {
  const Icon = ACTION_ICONS[type] ?? Bot;
  return (
    <span
      className={cn(
        'flex size-10 shrink-0 items-center justify-center rounded-(--lb-radius-button) bg-muted text-foreground/75',
        className,
      )}
    >
      <Icon aria-hidden className="size-5" />
    </span>
  );
}

/** The task state people act on: attention first, then what it is doing. */
export function taskState(
  task: ScheduledTask,
): 'needs_rebind' | 'circuit' | 'active' | 'paused' | 'completed' | 'archived' {
  if (task.status === 'needs_rebind') return 'needs_rebind';
  if (task.status === 'active' && task.circuit_state === 'open')
    return 'circuit';
  return task.status;
}

const STATE_TONE: Record<ReturnType<typeof taskState>, string> = {
  active: 'active',
  paused: 'neutral',
  completed: 'completed',
  archived: 'neutral',
  needs_rebind: 'failed',
  circuit: 'warning',
};

export function StateBadge({ task }: { task: ScheduledTask }) {
  const { t } = useTranslation();
  const state = taskState(task);
  return (
    <Badge
      className="max-w-full whitespace-normal wrap-anywhere"
      status={STATE_TONE[state]}
    >
      {state === 'circuit'
        ? t('schedules.circuitOpen')
        : t(`schedules.statuses.${state}`)}
    </Badge>
  );
}

const RUN_TONE: Record<string, string> = {
  completed: 'completed',
  failed: 'failed',
  interrupted: 'failed',
  misfired: 'warning',
  skipped: 'neutral',
  cancelled: 'neutral',
  running: 'running',
  retry_scheduled: 'warning',
};

export function runTone(status: string): string {
  return RUN_TONE[status] ?? 'neutral';
}

export function RunBadge({ status }: { status: string }) {
  const { t } = useTranslation();
  return (
    <Badge status={runTone(status)}>
      {t(`schedules.runStatuses.${status}`, { defaultValue: status })}
    </Badge>
  );
}

const DOT_CLASS: Record<string, string> = {
  completed: 'bg-emerald-500',
  failed: 'bg-red-500',
  running: 'bg-(--lb-link)',
  warning: 'bg-amber-500',
  neutral: 'bg-muted-foreground/40',
};

/** The last five runs, oldest first, as small dots. */
export function RunDots({ task }: { task: ScheduledTask }) {
  const { t } = useTranslation();
  const runs = recentRunsForDisplay(task);
  return (
    <div
      className="flex items-center gap-1"
      aria-label={t('schedules.recentRuns')}
      aria-description={t('knowledgeTasks.runOrder')}
      title={t('knowledgeTasks.runOrder')}
      dir="ltr"
      role="list"
    >
      {Array.from({ length: 5 }, (_, index) => {
        const run = runs[runs.length - 5 + index];
        const status = run?.status || 'empty';
        const dot = (
          <span
            role="listitem"
            aria-label={status}
            className={cn(
              'block size-2 rounded-full',
              run
                ? DOT_CLASS[runTone(status)] || DOT_CLASS.neutral
                : 'bg-border',
            )}
          />
        );
        return run ? (
          <Tooltip key={index}>
            <TooltipTrigger asChild>
              <span className="p-0.5">{dot}</span>
            </TooltipTrigger>
            <TooltipContent>
              <span className="block">{t('knowledgeTasks.runOrder')}</span>
              {t(`schedules.runStatuses.${status}`, { defaultValue: status })}
              {run.scheduled_for
                ? ` · ${formatDateTime(run.scheduled_for, task.timezone)}`
                : ''}
            </TooltipContent>
          </Tooltip>
        ) : (
          <span key={index} className="p-0.5">
            {dot}
          </span>
        );
      })}
    </div>
  );
}

/** A labelled shadcn select for short, fixed option lists. */
export function Choice({
  value,
  onChange,
  options,
  label,
  className,
  placeholder,
  disabled,
}: {
  value: string;
  onChange: (value: string) => void;
  options: Array<{ value: string; label: ReactNode }>;
  label?: string;
  className?: string;
  placeholder?: string;
  disabled?: boolean;
}) {
  return (
    <Select
      // Always controlled; an empty value shows the placeholder.
      value={value}
      onValueChange={(next) => next && onChange(next)}
      disabled={disabled}
    >
      <SelectTrigger className={cn('w-full', className)} aria-label={label}>
        <SelectValue placeholder={placeholder} />
      </SelectTrigger>
      <SelectContent>
        {options.map((option) => (
          <SelectItem key={option.value} value={option.value}>
            {option.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

function allTimezones(): string[] {
  const supported = (
    Intl as unknown as { supportedValuesOf?: (key: string) => string[] }
  ).supportedValuesOf;
  try {
    return supported ? supported('timeZone') : [];
  } catch {
    return [];
  }
}

const COMMON_TIMEZONES = [
  'Asia/Shanghai',
  'Asia/Tokyo',
  'Asia/Singapore',
  'Europe/London',
  'Europe/Berlin',
  'America/New_York',
  'America/Los_Angeles',
  'UTC',
];

export function TimezonePicker({
  value,
  onChange,
  disabled,
}: {
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const zones = useMemo(() => {
    const common = [...new Set([localTimezone(), ...COMMON_TIMEZONES])];
    const rest = allTimezones().filter((zone) => !common.includes(zone));
    return { common, rest };
  }, []);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          role="combobox"
          aria-label={t('schedules.timezone')}
          disabled={disabled}
          className="w-full justify-between font-normal"
        >
          <span className="truncate">{value}</span>
          <ChevronsUpDown className="size-4 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-72 p-0" align="start">
        <Command>
          <CommandInput placeholder={t('schedules.searchTimezone')} />
          <CommandList className="max-h-64">
            <CommandEmpty>{t('schedules.noTimezone')}</CommandEmpty>
            {[zones.common, zones.rest].map((group, index) =>
              group.length ? (
                <CommandGroup key={index}>
                  {group.map((zone) => (
                    <CommandItem
                      key={zone}
                      value={zone}
                      onSelect={() => {
                        onChange(zone);
                        setOpen(false);
                      }}
                    >
                      <Check
                        className={cn(
                          'size-4',
                          zone === value ? 'opacity-100' : 'opacity-0',
                        )}
                      />
                      {zone}
                    </CommandItem>
                  ))}
                </CommandGroup>
              ) : null,
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

/** A form row: label above, optional hint below. */
export function Field({
  label,
  hint,
  children,
  htmlFor,
  error,
}: {
  label: string;
  hint?: ReactNode;
  children: ReactNode;
  htmlFor?: string;
  error?: string;
}) {
  const field = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!error) return;
    field.current?.scrollIntoView({ block: 'nearest' });
    field.current
      ?.querySelector<HTMLElement>('input,textarea,[role="combobox"]')
      ?.focus({ preventScroll: true });
  }, [error]);
  return (
    <div
      ref={field}
      className={cn(
        'grid min-w-0 grid-cols-1 gap-1.5 wrap-anywhere scroll-my-4',
        error &&
          '[&_input]:border-destructive [&_textarea]:border-destructive [&_[role=combobox]]:border-destructive',
      )}
    >
      <label htmlFor={htmlFor} className="text-sm font-medium">
        {label}
      </label>
      {children}
      {error && (
        <p
          id={htmlFor ? htmlFor + '-error' : undefined}
          role="status"
          className="text-sm text-destructive"
        >
          {error}
        </p>
      )}
      {hint && !error && (
        <p className="text-xs text-muted-foreground">{hint}</p>
      )}
    </div>
  );
}
