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
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import type { Agent, Bot } from '@/app/infra/entities/api';
import type { ScheduledTask } from '@/app/infra/entities/schedule';
import {
  keepsAction,
  buildSchedulePayload,
  draftFromTask,
  draftProblem,
  type ScheduleDraft,
} from './helpers';
import { Choice, Field } from './parts';
import CadenceFields from './CadenceFields';
import ActionFields from './ActionFields';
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
  const workspace = useCurrentWorkspace();
  const canGroup =
    !!workspace?.permissions.includes('resource.manage') &&
    !!workspace?.permissions.includes('runtime.operate') &&
    (!task || task.can_edit_sandbox_group === true);
  const [draft, setDraft] = useState<ScheduleDraft>(() => draftFromTask(task));
  const [agents, setAgents] = useState<Agent[]>([]);
  const [bots, setBots] = useState<Bot[]>([]);
  const [saving, setSaving] = useState(false);
  const [showProblem, setShowProblem] = useState(false);

  const workflowOwned = task?.owner_type === 'workflow';
  const preserved = !!task && keepsAction(task);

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
        ? await backendClient.updateSchedule(
            task.uuid,
            payload,
            task.schedule_version,
          )
        : await backendClient.createSchedule(payload);
      toast.success(task ? t('schedules.updated') : t('schedules.created'));
      onSaved(saved);
      onOpenChange(false);
    } catch (cause) {
      if ((cause as { code?: string })?.code === 'config_conflict') {
        toast.error(t('plugins.configConflict'));
        return;
      }
      toast.error(
        (cause as { msg?: string }).msg || t('schedules.operationFailed'),
      );
    } finally {
      setSaving(false);
    }
  }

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
                      {task.owner_type === 'conversation'
                        ? t('schedules.reminderManaged')
                        : t('schedules.actionManaged')}
                    </p>
                  </div>
                ) : (
                  <ActionFields
                    draft={draft}
                    set={set}
                    agents={agents}
                    bots={bots}
                    canGroup={canGroup}
                  />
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
