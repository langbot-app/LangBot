import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { Copy, Plus, Trash2 } from 'lucide-react';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  ClearableInput,
  ClearableTextarea,
} from '@/components/ui/clearable-input';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Switch } from '@/components/ui/switch';
import type { WorkflowStep } from '@/app/infra/entities/api';
import { cronTime, scheduleMode } from '../lib/schedule';
import { useEditor } from './EditorContext';
import { useEventChoices } from './events';
import { BotOption } from '@/app/home/components/entity-select/EntityOptions';
import {
  BotSelect,
  Field,
  GroupedSelect,
  ListInput,
  OptionSelect,
} from './fields';

type Row = Record<string, unknown>;

const WEEKDAYS = [1, 2, 3, 4, 5, 6, 0];

const str = (value: unknown) => (typeof value === 'string' ? value : '');

function BotPicker({
  value,
  onChange,
}: {
  value: string;
  onChange: (value: string) => void;
}) {
  const { t } = useTranslation();
  const { resources } = useEditor();
  if (!resources.bots.length) {
    return (
      <p className="text-xs text-muted-foreground">
        {t('workflows.triggers.noBots')}
      </p>
    );
  }
  return <BotSelect value={value} onChange={(next) => onChange(next ?? '')} />;
}

function CommandFields({
  trigger,
  update,
}: {
  trigger: Row;
  update: (patch: Row) => void;
}) {
  const { t } = useTranslation();
  const { resources } = useEditor();
  const args = (trigger.args as Row[]) ?? [];
  const bots =
    trigger.bots === 'all' || !trigger.bots
      ? 'all'
      : (trigger.bots as string[]);
  return (
    <>
      <Field label={t('workflows.triggers.command.name')}>
        <div className="flex items-center rounded-md border pl-2.5 focus-within:ring-[3px] focus-within:ring-ring/50">
          <span className="text-sm text-muted-foreground">/</span>
          <ClearableInput
            inputClassName="border-0 pl-0.5 shadow-none focus-visible:ring-0"
            value={str(trigger.name)}
            placeholder={t('workflows.triggers.command.namePlaceholder')}
            onChange={(event) =>
              update({ name: event.target.value.replace(/[\s/]/g, '') })
            }
          />
        </div>
      </Field>
      <Field label={t('workflows.triggers.command.aliases')}>
        <ListInput
          value={(trigger.aliases as string[]) ?? []}
          placeholder={t('workflows.triggers.command.aliasesPlaceholder')}
          clean={(item) => item.replace(/\//g, '')}
          onChange={(aliases) => update({ aliases })}
        />
      </Field>
      <Field
        label={t('workflows.triggers.command.args')}
        hint={t('workflows.triggers.command.argsHint')}
      >
        <div className="space-y-1.5">
          {args.map((arg, index) => (
            <div key={index} className="flex items-center gap-2">
              <ClearableInput
                inputClassName="h-8"
                value={str(arg.name)}
                placeholder={t('workflows.triggers.command.argPlaceholder')}
                onChange={(event) =>
                  update({
                    args: args.map((item, i) =>
                      i === index
                        ? { ...item, name: event.target.value.trim() }
                        : item,
                    ),
                  })
                }
              />
              <Label className="font-normal flex shrink-0 items-center gap-1.5 text-xs text-muted-foreground">
                <Checkbox
                  checked={arg.required === true}
                  onCheckedChange={(checked) =>
                    update({
                      args: args.map((item, i) =>
                        i === index
                          ? { ...item, required: checked === true }
                          : item,
                      ),
                    })
                  }
                />
                {t('workflows.triggers.command.required')}
              </Label>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="size-8 shrink-0 text-muted-foreground"
                onClick={() =>
                  update({ args: args.filter((_, i) => i !== index) })
                }
              >
                <Trash2 className="size-3.5" />
              </Button>
            </div>
          ))}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 px-2 text-xs"
            onClick={() =>
              update({ args: [...args, { name: '', required: false }] })
            }
          >
            <Plus className="size-3.5" />
            {t('workflows.triggers.command.addArg')}
          </Button>
        </div>
      </Field>
      <Field label={t('workflows.triggers.command.description')}>
        <ClearableTextarea
          rows={1}
          className="field-sizing-content min-h-9 resize-none py-1.5"
          value={str(trigger.description)}
          placeholder={t('workflows.triggers.command.descriptionPlaceholder')}
          onChange={(event) => update({ description: event.target.value })}
        />
      </Field>
      <Field label={t('workflows.triggers.command.bots')}>
        <div className="space-y-1.5 rounded-md border p-2">
          <Label className="font-normal flex items-center gap-2 text-sm">
            <Checkbox
              checked={bots === 'all'}
              onCheckedChange={(checked) =>
                update({ bots: checked === true ? 'all' : [] })
              }
            />
            {t('workflows.triggers.command.allBots')}
          </Label>
          {bots !== 'all' &&
            resources.bots.map((bot) => (
              <Label
                key={bot.uuid}
                className="flex items-center gap-2 pl-6 text-sm font-normal"
              >
                <Checkbox
                  checked={bots.includes(bot.uuid)}
                  onCheckedChange={(checked) =>
                    update({
                      bots:
                        checked === true
                          ? [...bots, bot.uuid]
                          : bots.filter((item) => item !== bot.uuid),
                    })
                  }
                />
                <BotOption bot={bot} />
              </Label>
            ))}
        </div>
      </Field>
      <div className="flex items-center justify-between gap-3">
        <div>
          <p className="text-sm font-medium">
            {t('workflows.triggers.command.adminOnly')}
          </p>
          <p className="text-xs text-muted-foreground">
            {t('workflows.triggers.command.adminOnlyHint')}
          </p>
        </div>
        <Switch
          checked={trigger.admin_only === true}
          onCheckedChange={(checked) => update({ admin_only: checked })}
        />
      </div>
    </>
  );
}

function ScheduleFields({
  trigger,
  update,
}: {
  trigger: Row;
  update: (patch: Row) => void;
}) {
  const { t } = useTranslation();
  const { timezone } = useEditor();
  const mode = scheduleMode(trigger);
  const cron = str(trigger.cron) || '0 8 * * *';
  const targets = (trigger.targets as Row[]) ?? [];
  const setTime = (time: string, weekday?: string) => {
    const [hour = '8', minute = '0'] = time.split(':');
    const day = weekday ?? (mode === 'weekly' ? cron.split(' ')[4] : '*');
    update({
      cron: `${Number(minute)} ${Number(hour)} * * ${day}`,
      every: undefined,
    });
  };
  return (
    <>
      <Field
        label={t('workflows.triggers.schedule.when')}
        hint={t('workflows.triggers.schedule.timezone', { timezone })}
      >
        <div className="flex flex-wrap gap-1.5">
          <OptionSelect
            className="w-32"
            value={mode}
            onChange={(value) => {
              if (value === 'interval') update({ every: 60, cron: undefined });
              else if (value === 'daily')
                update({ cron: '0 8 * * *', every: undefined });
              else if (value === 'weekly')
                update({ cron: '0 8 * * 1', every: undefined });
              else update({ cron, every: undefined });
            }}
            options={(['daily', 'weekly', 'interval', 'cron'] as const).map(
              (value) => ({
                value,
                label: t(`workflows.triggers.schedule.modes.${value}`),
              }),
            )}
          />
          {mode === 'weekly' && (
            <OptionSelect
              className="w-28"
              value={cron.split(' ')[4]}
              onChange={(value) => setTime(cronTime(cron), value)}
              options={WEEKDAYS.map((day) => ({
                value: String(day),
                label: t(`workflows.triggers.weekdays.${day}`),
              }))}
            />
          )}
          {(mode === 'daily' || mode === 'weekly') && (
            <Input
              type="time"
              className="w-32"
              value={cronTime(cron)}
              onChange={(event) => setTime(event.target.value)}
            />
          )}
          {mode === 'interval' && (
            <div className="flex items-center gap-1.5 text-sm">
              <Input
                type="number"
                min={1}
                max={1440}
                className="w-24"
                value={String(trigger.every ?? 60)}
                onChange={(event) =>
                  update({
                    every: Math.min(
                      1440,
                      Math.max(1, Number(event.target.value) || 1),
                    ),
                  })
                }
              />
              {t('workflows.triggers.schedule.minutes')}
            </div>
          )}
          {mode === 'cron' && (
            <ClearableInput
              className="w-40 font-mono"
              value={cron}
              placeholder="0 8 * * 1-5"
              onChange={(event) => update({ cron: event.target.value })}
            />
          )}
        </div>
      </Field>
      <Field
        label={t('workflows.triggers.bot')}
        hint={t('workflows.triggers.schedule.botHint')}
      >
        <BotPicker
          value={str(trigger.bot_uuid)}
          onChange={(value) => update({ bot_uuid: value })}
        />
      </Field>
      <Field
        label={t('workflows.triggers.schedule.targets')}
        hint={t('workflows.triggers.schedule.targetsHint')}
      >
        <div className="space-y-1.5">
          {targets.map((target, index) => (
            <div key={index} className="flex gap-1.5">
              <OptionSelect
                className="w-24 shrink-0"
                value={str(target.type) || 'group'}
                onChange={(value) =>
                  update({
                    targets: targets.map((item, i) =>
                      i === index ? { ...item, type: value } : item,
                    ),
                  })
                }
                options={[
                  { value: 'group', label: t('workflows.send.group') },
                  { value: 'person', label: t('workflows.send.person') },
                ]}
              />
              <ClearableInput
                value={str(target.id)}
                placeholder={t('workflows.send.targetId')}
                onChange={(event) =>
                  update({
                    targets: targets.map((item, i) =>
                      i === index
                        ? { ...item, id: event.target.value.trim() }
                        : item,
                    ),
                  })
                }
              />
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="size-9 shrink-0 text-muted-foreground"
                onClick={() =>
                  update({ targets: targets.filter((_, i) => i !== index) })
                }
              >
                <Trash2 className="size-3.5" />
              </Button>
            </div>
          ))}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 px-2 text-xs"
            onClick={() =>
              update({ targets: [...targets, { type: 'group', id: '' }] })
            }
          >
            <Plus className="size-3.5" />
            {t('workflows.triggers.schedule.addTarget')}
          </Button>
        </div>
      </Field>
    </>
  );
}

function EventFields({
  trigger,
  update,
}: {
  trigger: Row;
  update: (patch: Row) => void;
}) {
  const { t } = useTranslation();
  const groups = useEventChoices();
  const events = (trigger.events as string[]) ?? [];
  const current = groups
    .flatMap((group) => group.events)
    .find((event) => event.value === events[0]);
  return (
    <>
      <Field label={t('workflows.starts.event')}>
        <GroupedSelect
          value={events[0] ?? ''}
          groups={groups.map((group) => ({
            label: group.label,
            options: group.events,
          }))}
          onChange={(event) => update({ events: [event] })}
          placeholder={t('workflows.starts.eventTitle')}
        />
      </Field>
      {current && (
        <p className="text-xs text-muted-foreground">
          {current.unsupported
            ? t('workflows.starts.unsupported')
            : current.note &&
              t('workflows.platform.supportedBy', { names: current.note })}
        </p>
      )}
      <p className="text-xs text-muted-foreground">
        {t('workflows.triggers.event.hint')}
      </p>
      <Button asChild variant="link" className="h-auto p-0 text-xs">
        <Link to="/home/bots">{t('workflows.start.openBots')}</Link>
      </Button>
    </>
  );
}

function WebhookFields({
  trigger,
  update,
}: {
  trigger: Row;
  update: (patch: Row) => void;
}) {
  const { t } = useTranslation();
  const { workflowId } = useEditor();
  const secret = str(trigger.secret);
  const bot = str(trigger.bot_uuid);
  const url =
    secret && bot
      ? `${window.location.origin}/api/v1/workflows/hooks/${bot}/${workflowId}/${secret}`
      : '';
  return (
    <>
      <Field
        label={t('workflows.triggers.bot')}
        hint={t('workflows.triggers.webhook.botHint')}
      >
        <BotPicker
          value={bot}
          onChange={(value) => update({ bot_uuid: value })}
        />
      </Field>
      <Field
        label={t('workflows.triggers.webhook.url')}
        hint={t('workflows.triggers.webhook.urlHint')}
      >
        {url ? (
          <div className="flex gap-1.5">
            <ClearableInput
              readOnly
              value={url}
              className="font-mono text-xs"
            />
            <Button
              type="button"
              variant="outline"
              size="icon"
              aria-label={t('common.copy', { defaultValue: 'Copy' })}
              onClick={() => {
                void navigator.clipboard.writeText(url);
                toast.success(t('workflows.triggers.webhook.copied'));
              }}
            >
              <Copy className="size-4" />
            </Button>
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">
            {t('workflows.triggers.webhook.saveFirst')}
          </p>
        )}
      </Field>
    </>
  );
}

/** Settings of one start. */
export default function TriggerForm({
  step,
  config,
  set,
}: {
  step: WorkflowStep;
  config: Row;
  set: (patch: Row) => void;
}) {
  const { t } = useTranslation();
  const { issues } = useEditor();
  const problems = issues.filter(
    (issue) => issue.node_id === step.id && issue.severity === 'error',
  );
  return (
    <div className="space-y-4" data-testid={`trigger-${config.type}`}>
      {problems.map((issue) => (
        <p key={issue.code} className="text-xs text-destructive">
          {t(`workflows.issues.${issue.code}`, { defaultValue: issue.code })}
        </p>
      ))}
      {config.type === 'message' && (
        <>
          <p className="text-sm text-muted-foreground">
            {t('workflows.start.messageHint')}
          </p>
          <Button asChild variant="link" className="h-auto p-0 text-xs">
            <Link to="/home/bots">{t('workflows.start.openBots')}</Link>
          </Button>
        </>
      )}
      {config.type === 'command' && (
        <CommandFields trigger={config} update={set} />
      )}
      {config.type === 'schedule' && (
        <ScheduleFields trigger={config} update={set} />
      )}
      {config.type === 'event' && <EventFields trigger={config} update={set} />}
      {config.type === 'webhook' && (
        <WebhookFields trigger={config} update={set} />
      )}
    </div>
  );
}
