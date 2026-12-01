import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { ChevronDown, ExternalLink, Loader2 } from 'lucide-react';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import { Textarea } from '@/components/ui/textarea';
import { cn } from '@/lib/utils';
import { backendClient } from '@/app/infra/http';
import type { Agent, Bot } from '@/app/infra/entities/api';
import type { ScheduledTask } from '@/app/infra/entities/schedule';
import {
  BotOption,
  ProcessorOption,
} from '@/app/home/components/entity-select/EntityOptions';
import {
  PRESERVED_ACTION_TYPES,
  buildSchedulePayload,
  draftFromTask,
  draftProblem,
  type ScheduleDraft,
} from './helpers';
import { ACTION_ICONS, Choice, Field } from './parts';
import CadenceFields from './CadenceFields';
import { ActionSummary } from './ScheduleSheet';

function Section({
  title,
  children,
}: {
  title: string;
  children: React.ReactNode;
}) {
  return (
    <section className="grid gap-4">
      <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        {title}
      </h3>
      {children}
    </section>
  );
}

export default function ScheduleEditor({
  open,
  onOpenChange,
  task,
  onSaved,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The task being edited; null creates a new one. */
  task: ScheduledTask | null;
  onSaved: (task: ScheduledTask) => void;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState<ScheduleDraft>(() => draftFromTask(task));
  const [agents, setAgents] = useState<Agent[]>([]);
  const [bots, setBots] = useState<Bot[]>([]);
  const [saving, setSaving] = useState(false);
  const [showProblem, setShowProblem] = useState(false);

  const workflowOwned = task?.owner_type === 'workflow';
  const preserved = !!task && PRESERVED_ACTION_TYPES.includes(task.action_type);

  useEffect(() => {
    if (!open) return;
    setDraft(draftFromTask(task));
    setShowProblem(false);
    let cancelled = false;
    // New schedules follow the Workspace time zone once it is set.
    if (!task)
      backendClient
        .getWorkspaceTimezone()
        .then((setting) => {
          if (!cancelled && setting.configured)
            setDraft((current) => ({ ...current, timezone: setting.timezone }));
        })
        .catch(() => undefined);
    Promise.all([backendClient.getAgents(), backendClient.getBots()])
      .then(([agentResponse, botResponse]) => {
        if (cancelled) return;
        setAgents(agentResponse.agents || []);
        setBots(botResponse.bots || []);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [open, task]);

  const set = <K extends keyof ScheduleDraft>(
    key: K,
    value: ScheduleDraft[K],
  ) => setDraft((current) => ({ ...current, [key]: value }));

  const problem = draftProblem(draft, task);

  async function save() {
    if (problem) {
      setShowProblem(true);
      return;
    }
    setSaving(true);
    try {
      const payload = buildSchedulePayload(draft, task || undefined);
      const saved = task
        ? await backendClient.updateSchedule(task.uuid, payload)
        : await backendClient.createSchedule(payload);
      toast.success(task ? t('schedules.updated') : t('schedules.created'));
      onSaved(saved);
      onOpenChange(false);
    } catch (cause) {
      toast.error(
        (cause as { msg?: string }).msg || t('schedules.operationFailed'),
      );
    } finally {
      setSaving(false);
    }
  }

  const botOptions = bots.map((bot) => ({
    value: bot.uuid || '',
    label: <BotOption bot={bot} />,
  }));
  const needsTarget = draft.action_type === 'bot_message' || draft.deliver;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex max-h-[92vh] flex-col gap-0 p-0 sm:max-w-2xl">
        <DialogHeader className="border-b px-6 py-4">
          <DialogTitle>
            {task ? t('schedules.edit') : t('schedules.create')}
          </DialogTitle>
          <DialogDescription>
            {workflowOwned
              ? t('schedules.workflowReadonly')
              : t('schedules.editorDescription')}
          </DialogDescription>
        </DialogHeader>

        <div className="grid min-h-0 flex-1 gap-8 overflow-y-auto px-6 py-5">
          <Section title={t('schedules.sections.basic')}>
            <Field label={t('common.name')} htmlFor="schedule-name">
              <Input
                id="schedule-name"
                value={draft.name}
                placeholder={t('schedules.namePlaceholder')}
                onChange={(event) => set('name', event.target.value)}
              />
            </Field>
            <Field label={t('schedules.note')} htmlFor="schedule-description">
              <Textarea
                id="schedule-description"
                rows={2}
                value={draft.description}
                placeholder={t('schedules.notePlaceholder')}
                onChange={(event) => set('description', event.target.value)}
              />
            </Field>
          </Section>

          {workflowOwned && task ? (
            <div className="rounded-lg border bg-muted/30 p-4 text-sm">
              <ActionSummary task={task} />
              <Button asChild variant="outline" size="sm" className="mt-3">
                <Link to={`/home/workflows?id=${task.owner_ref}`}>
                  <ExternalLink className="size-4" />
                  {t('schedules.openWorkflow')}
                </Link>
              </Button>
            </div>
          ) : (
            <>
              <Section title={t('schedules.sections.what')}>
                {preserved && task ? (
                  <div className="rounded-lg border bg-muted/30 p-4 text-sm">
                    <ActionSummary task={task} />
                    <p className="mt-2 text-xs text-muted-foreground">
                      {t('schedules.actionManaged')}
                    </p>
                  </div>
                ) : (
                  <>
                    <div
                      role="radiogroup"
                      aria-label={t('schedules.action')}
                      className="grid gap-2 sm:grid-cols-2"
                    >
                      {(['agent', 'bot_message'] as const).map((type) => {
                        const Icon = ACTION_ICONS[type];
                        const active = draft.action_type === type;
                        return (
                          <button
                            key={type}
                            type="button"
                            role="radio"
                            aria-checked={active}
                            onClick={() => set('action_type', type)}
                            className={cn(
                              'flex items-start gap-3 rounded-lg border p-3 text-left transition-colors',
                              active
                                ? 'border-blue-500 bg-blue-500/5 ring-1 ring-blue-500'
                                : 'hover:bg-muted/50',
                            )}
                          >
                            <Icon
                              className={cn(
                                'mt-0.5 size-4 shrink-0',
                                active
                                  ? 'text-blue-600 dark:text-blue-400'
                                  : 'text-muted-foreground',
                              )}
                            />
                            <span>
                              <span className="block text-sm font-medium">
                                {t(`schedules.kinds.${type}.title`)}
                              </span>
                              <span className="block text-xs text-muted-foreground">
                                {t(`schedules.kinds.${type}.hint`)}
                              </span>
                            </span>
                          </button>
                        );
                      })}
                    </div>

                    {draft.action_type === 'agent' ? (
                      <>
                        <Field label={t('schedules.agent')}>
                          <Choice
                            label={t('schedules.agent')}
                            value={draft.agent_uuid}
                            onChange={(value) => set('agent_uuid', value)}
                            placeholder={t('schedules.selectAgent')}
                            options={agents.map((agent) => ({
                              value: agent.uuid || '',
                              label: (
                                <ProcessorOption
                                  kind={agent.kind}
                                  emoji={agent.emoji}
                                  name={agent.name}
                                />
                              ),
                            }))}
                          />
                        </Field>
                        <Field
                          label={t('schedules.prompt')}
                          htmlFor="schedule-prompt"
                          hint={t('schedules.promptHint')}
                        >
                          <Textarea
                            id="schedule-prompt"
                            rows={4}
                            value={draft.prompt_template}
                            placeholder={t('schedules.promptPlaceholder')}
                            onChange={(event) =>
                              set('prompt_template', event.target.value)
                            }
                          />
                        </Field>
                        <label className="flex items-center justify-between gap-4 rounded-lg border p-3">
                          <span>
                            <span className="block text-sm font-medium">
                              {t('schedules.deliverResult')}
                            </span>
                            <span className="block text-xs text-muted-foreground">
                              {t('schedules.deliverResultHint')}
                            </span>
                          </span>
                          <Switch
                            checked={draft.deliver}
                            onCheckedChange={(value) => set('deliver', value)}
                            aria-label={t('schedules.deliverResult')}
                          />
                        </label>
                      </>
                    ) : (
                      <Field
                        label={t('schedules.message')}
                        htmlFor="schedule-message"
                      >
                        <Textarea
                          id="schedule-message"
                          rows={4}
                          value={draft.message}
                          placeholder={t('schedules.messagePlaceholder')}
                          onChange={(event) =>
                            set('message', event.target.value)
                          }
                        />
                      </Field>
                    )}

                    {needsTarget && (
                      <div className="grid gap-4 rounded-lg border bg-muted/20 p-4">
                        <Field label={t('schedules.bot')}>
                          {bots.length ? (
                            <Choice
                              label={t('schedules.bot')}
                              value={draft.bot_uuid}
                              onChange={(value) => set('bot_uuid', value)}
                              placeholder={t('schedules.selectBot')}
                              options={botOptions}
                            />
                          ) : (
                            <p className="text-sm text-muted-foreground">
                              {t('schedules.noBots')}
                            </p>
                          )}
                        </Field>
                        <Field
                          label={t('schedules.sendTo')}
                          hint={t('schedules.targetHint')}
                        >
                          <div className="flex gap-2">
                            <Choice
                              className="w-28 shrink-0"
                              label={t('schedules.targetType')}
                              value={draft.target_type}
                              onChange={(value) => set('target_type', value)}
                              options={[
                                {
                                  value: 'group',
                                  label: t('schedules.targetGroup'),
                                },
                                {
                                  value: 'person',
                                  label: t('schedules.targetPerson'),
                                },
                              ]}
                            />
                            <Input
                              aria-label={t('schedules.targetId')}
                              value={draft.target_id}
                              placeholder={t('schedules.targetIdPlaceholder')}
                              onChange={(event) =>
                                set('target_id', event.target.value)
                              }
                            />
                          </div>
                        </Field>
                        {draft.action_type === 'agent' && (
                          <>
                            <Field label={t('schedules.deliveryCondition')}>
                              <Choice
                                label={t('schedules.deliveryCondition')}
                                value={draft.delivery_condition}
                                onChange={(value) =>
                                  set(
                                    'delivery_condition',
                                    value as ScheduleDraft['delivery_condition'],
                                  )
                                }
                                options={(
                                  [
                                    'always',
                                    'on_non_empty',
                                    'on_failure',
                                  ] as const
                                ).map((value) => ({
                                  value,
                                  label: t(`schedules.conditions.${value}`),
                                }))}
                              />
                            </Field>
                            <label className="flex items-center justify-between gap-4">
                              <span>
                                <span className="block text-sm font-medium">
                                  {t('schedules.continueSession')}
                                </span>
                                <span className="block text-xs text-muted-foreground">
                                  {t('schedules.continueSessionHint')}
                                </span>
                              </span>
                              <Switch
                                checked={draft.continue_session}
                                onCheckedChange={(value) =>
                                  set('continue_session', value)
                                }
                                aria-label={t('schedules.continueSession')}
                              />
                            </label>
                          </>
                        )}
                      </div>
                    )}
                  </>
                )}
              </Section>

              <Section title={t('schedules.sections.when')}>
                <CadenceFields
                  value={draft}
                  onChange={(patch) =>
                    setDraft((current) => ({ ...current, ...patch }))
                  }
                />
              </Section>

              <Collapsible>
                <CollapsibleTrigger className="group flex items-center gap-1.5 text-sm font-medium text-muted-foreground hover:text-foreground">
                  <ChevronDown className="size-4 transition-transform group-data-[state=open]:rotate-180" />
                  {t('schedules.sections.advanced')}
                </CollapsibleTrigger>
                <CollapsibleContent className="mt-4 grid gap-4 sm:grid-cols-2">
                  <Field
                    label={t('schedules.timeoutMinutes')}
                    htmlFor="schedule-timeout"
                  >
                    <Input
                      id="schedule-timeout"
                      type="number"
                      min={1}
                      value={draft.timeout_minutes}
                      onChange={(event) =>
                        set('timeout_minutes', event.target.value)
                      }
                    />
                  </Field>
                  <Field
                    label={t('schedules.retries')}
                    hint={t('schedules.retriesHint')}
                  >
                    <Choice
                      label={t('schedules.retries')}
                      value={draft.max_attempts}
                      onChange={(value) => set('max_attempts', value)}
                      options={['0', '2', '3'].map((value) => ({
                        value,
                        label: t(`schedules.retryOptions.${value}`),
                      }))}
                    />
                  </Field>
                  <label className="flex items-center justify-between gap-4 rounded-lg border p-3 sm:col-span-2">
                    <span>
                      <span className="block text-sm font-medium">
                        {t('schedules.catchUp')}
                      </span>
                      <span className="block text-xs text-muted-foreground">
                        {t('schedules.catchUpHint')}
                      </span>
                    </span>
                    <Switch
                      checked={draft.catch_up}
                      onCheckedChange={(value) => set('catch_up', value)}
                      aria-label={t('schedules.catchUp')}
                    />
                  </label>
                </CollapsibleContent>
              </Collapsible>
            </>
          )}
        </div>

        <DialogFooter className="items-center border-t px-6 py-3 sm:justify-between">
          <p
            className={cn(
              'text-xs text-destructive',
              !(showProblem && problem) && 'invisible',
            )}
            role="status"
          >
            {problem ? t(problem) : ''}
          </p>
          <div className="flex gap-2">
            <Button variant="outline" onClick={() => onOpenChange(false)}>
              {t('common.cancel')}
            </Button>
            <Button onClick={() => void save()} disabled={saving}>
              {saving && <Loader2 className="size-4 animate-spin" />}
              {t('common.save')}
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
