import { useEffect, useRef, useState } from 'react';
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
import { Label } from '@/components/ui/label';
import { Switch } from '@/components/ui/switch';
import type { WorkflowStep } from '@/app/infra/entities/api';
import {
  cadenceTrigger,
  triggerCadence,
  triggerPreview,
} from '../lib/schedule';
import CadenceFields from '@/app/home/schedules/CadenceFields';
import ScheduleStartStatus from '@/app/home/schedules/ScheduleStartStatus';
import type { Cadence } from '@/app/home/schedules/helpers';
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

const str = (value: unknown) => (typeof value === 'string' ? value : '');

/**
 * The schedule start's "when", edited with the same control as the schedules
 * page. Local state keeps the chosen form (e.g. Cron) even when its value
 * also matches a friendlier one; outside changes (undo) resync it.
 */
function ScheduleWhen({
  trigger,
  update,
  timezone,
}: {
  trigger: Row;
  update: (patch: Row) => void;
  timezone: string;
}) {
  const [cadence, setCadence] = useState<Cadence>(() =>
    triggerCadence(trigger, timezone),
  );
  const written = useRef<string>('');
  const stored = JSON.stringify([trigger.cron, trigger.every, trigger.run_at]);
  useEffect(() => {
    if (stored === written.current) return;
    setCadence(triggerCadence(trigger, timezone));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stored]);
  useEffect(() => {
    setCadence((current) => ({ ...current, timezone }));
  }, [timezone]);
  return (
    <CadenceFields
      value={cadence}
      narrow
      idPrefix="start"
      timezone={{ hint: timezone }}
      preview={triggerPreview}
      onChange={(patch) => {
        const next = { ...cadence, ...patch, timezone };
        if (next.frequency === 'once' && !next.run_at) {
          const tomorrow = new Date(Date.now() + 86400000);
          next.run_at = `${tomorrow.toISOString().slice(0, 10)}T09:00`;
        }
        setCadence(next);
        const fields = cadenceTrigger(next);
        written.current = JSON.stringify([
          fields.cron,
          fields.every,
          fields.run_at,
        ]);
        update(fields);
      }}
    />
  );
}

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
  startId,
}: {
  trigger: Row;
  update: (patch: Row) => void;
  startId: string;
}) {
  const { t } = useTranslation();
  const { timezone, workflowId } = useEditor();
  const targets = (trigger.targets as Row[]) ?? [];
  return (
    <>
      <Field
        label={t('workflows.triggers.schedule.when')}
        hint={t('workflows.triggers.schedule.timezone', { timezone })}
      >
        <ScheduleWhen
          key={startId}
          trigger={trigger}
          update={update}
          timezone={timezone}
        />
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
      {workflowId && startId && (
        <ScheduleStartStatus workflowId={workflowId} startId={startId} />
      )}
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
        <ScheduleFields trigger={config} update={set} startId={step.id} />
      )}
      {config.type === 'event' && <EventFields trigger={config} update={set} />}
      {config.type === 'webhook' && (
        <WebhookFields trigger={config} update={set} />
      )}
    </div>
  );
}
