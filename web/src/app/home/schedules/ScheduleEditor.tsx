import { useEffect, useRef, useState } from 'react';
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
import { SchedulePlan } from './SchedulePlan';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import { Textarea } from '@/components/ui/textarea';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import { useScheduleResources } from './useScheduleResources';
import type { ScheduledTask } from '@/app/infra/entities/schedule';
import {
  keepsAction,
  buildSchedulePayload,
  draftFromTask,
  cadenceProblem,
  draftProblem,
  type ScheduleDraft,
} from './helpers';
import { Choice, Field } from './parts';
import CadenceFields from './CadenceFields';
import ActionFields, { ActionKinds } from './ActionFields';
import { CreateFlow } from '@/app/home/components/create-flow';
import { useUnsavedChanges } from '../components/assistant/unsaved-changes';
import ScheduleReview from './ScheduleReview';
import { ActionSummary } from './ScheduleSheet';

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
  const resources = useScheduleResources(open);
  const { agents, bots } = resources;
  const [saving, setSaving] = useState(false);
  const [showProblem, setShowProblem] = useState(false);

  const [step, setStep] = useState(0);
  const [editTab, setEditTab] = useState('basic');
  const timezoneChosen = useRef(false);
  useUnsavedChanges(
    open &&
      (!task || JSON.stringify(draft) !== JSON.stringify(draftFromTask(task))),
  );

  const workflowOwned = task?.owner_type === 'workflow';
  const preserved = !!task && keepsAction(task);

  useEffect(() => {
    if (!open) return;
    setDraft(draftFromTask(task));
    setShowProblem(false);
    setEditTab('basic');
    let cancelled = false;
    // New schedules follow the Workspace time zone once it is set.
    if (!task)
      backendClient
        .getWorkspaceTimezone()
        .then((setting) => {
          if (!cancelled && !timezoneChosen.current && setting.configured)
            setDraft((current) => ({ ...current, timezone: setting.timezone }));
        })
        .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [open, task]);

  const set = <K extends keyof ScheduleDraft>(
    key: K,
    value: ScheduleDraft[K],
  ) => {
    setShowProblem(false);
    setDraft((current) => ({ ...current, [key]: value }));
  };

  const problem = draftProblem(draft, task);
  const nameError =
    showProblem && problem === 'schedules.errors.name' ? t(problem) : undefined;
  const actionError =
    showProblem && problem && draft.name.trim() && !cadenceProblem(draft)
      ? problem
      : null;
  const needsBot = draft.action_type !== 'agent';
  const needsAgent =
    draft.action_type === 'agent' ||
    (draft.action_type === 'conversation' && draft.processor_mode === 'agent');
  const missingResource =
    (needsBot && !bots?.length) ||
    (needsAgent &&
      !agents?.some(
        (agent) => agent.kind === 'agent' || agent.kind === 'event_processor',
      ));

  async function save() {
    if (saving || !workspace?.permissions.includes('resource.manage')) return;
    if (problem) {
      if (task)
        setEditTab(
          !draft.name.trim() || cadenceProblem(draft) ? 'basic' : 'what',
        );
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

  const name = (
    <Field label={t('common.name')} htmlFor="schedule-name" error={nameError}>
      <Input
        id="schedule-name"
        aria-invalid={!!nameError}
        aria-describedby={nameError ? 'schedule-name-error' : undefined}
        value={draft.name}
        placeholder={t('schedules.namePlaceholder')}
        onChange={(event) => set('name', event.target.value)}
      />
    </Field>
  );
  const note = (
    <Field label={t('schedules.note')} htmlFor="schedule-description">
      <Textarea
        id="schedule-description"
        rows={2}
        value={draft.description}
        placeholder={t('schedules.notePlaceholder')}
        onChange={(event) => set('description', event.target.value)}
      />
    </Field>
  );
  const action = (
    <ActionFields
      showKinds={!!task}
      draft={draft}
      set={set}
      resources={resources}
      problem={actionError}
      canGroup={canGroup}
    />
  );
  const cadence = (
    <CadenceFields
      value={draft}
      onChange={(patch) => {
        if (patch.timezone !== undefined) timezoneChosen.current = true;
        setDraft((current) => ({ ...current, ...patch }));
      }}
    />
  );
  const advanced = (
    <Collapsible>
      <CollapsibleTrigger className="group flex items-center gap-1.5 text-sm font-medium text-muted-foreground hover:text-foreground">
        <ChevronDown className="size-4 transition-transform group-data-[state=open]:rotate-180" />
        {t('schedules.sections.advanced')}
      </CollapsibleTrigger>
      <CollapsibleContent className="mt-4 grid gap-4 sm:grid-cols-2">
        <Field label={t('schedules.timeoutMinutes')} htmlFor="schedule-timeout">
          <Input
            id="schedule-timeout"
            type="number"
            min={1}
            value={draft.timeout_minutes}
            onChange={(event) => set('timeout_minutes', event.target.value)}
          />
        </Field>
        <Field label={t('schedules.retries')} hint={t('schedules.retriesHint')}>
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
        <label className="flex items-center justify-between gap-4 sm:col-span-2">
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
  );

  if (!task) {
    const steps = [
      t('schedules.sections.basic'),
      t('schedules.sections.when'),
      t('schedules.sections.what'),
      t('resourceUx.review'),
    ];
    const currentProblem =
      step === 0
        ? !draft.name.trim() && 'schedules.errors.name'
        : step === 1
          ? newScheduleTimeProblem()
          : problem;

    function newScheduleTimeProblem() {
      if (
        (draft.frequency === 'daily' || draft.frequency === 'weekly') &&
        !draft.time
      )
        return 'schedules.previewInvalid';
      if (
        draft.frequency === 'interval' &&
        (!Number.isInteger(Number(draft.interval_value)) ||
          Number(draft.interval_value) < 1)
      )
        return 'schedules.errors.interval';
      return cadenceProblem(draft);
    }

    function advance() {
      // A one-off time may expire while the rest of the form is open.
      if (step > 0 && newScheduleTimeProblem()) {
        setStep(1);
        setShowProblem(true);
        return;
      }
      if (currentProblem) {
        setShowProblem(true);
        return;
      }
      if (step === 3) {
        void save();
        return;
      }
      if (step === 1) timezoneChosen.current = true;
      setShowProblem(false);
      setStep(step + 1);
    }

    return (
      <div className="h-full min-w-0 overflow-y-auto">
        <CreateFlow
          className="wrap-anywhere"
          step={step}
          steps={steps}
          title={
            [
              t('schedules.create'),
              t('resourceUx.when'),
              t(`schedules.kinds.${draft.action_type}.title`),
              draft.name.trim(),
            ][step]
          }
          description={
            [
              undefined,
              draft.name,
              t(`schedules.kinds.${draft.action_type}.hint`),
              t('resourceUx.scheduled'),
            ][step]
          }
          onCancel={saving ? undefined : () => onOpenChange(false)}
          onBack={
            step && !saving
              ? () => {
                  setShowProblem(false);
                  setStep(step - 1);
                }
              : undefined
          }
          aside={step === 0 ? <SchedulePlan /> : null}
          actions={
            <Button
              type="button"
              onClick={advance}
              disabled={saving || (step === 2 && missingResource)}
            >
              {saving && <Loader2 className="size-4 animate-spin" />}
              {step === 3 ? t('common.create') : t('common.next')}
            </Button>
          }
        >
          <fieldset className="grid min-w-0 gap-5" disabled={saving}>
            {step === 0 && (
              <>
                <ActionKinds draft={draft} set={set} />
                {name}
              </>
            )}
            {step === 1 && (
              <>
                {cadence}
                {showProblem && currentProblem && (
                  <p className="text-sm text-destructive" role="status">
                    {t(currentProblem)}
                  </p>
                )}
              </>
            )}
            {step === 2 && action}
            {step === 3 && (
              <>
                <ScheduleReview
                  draft={draft}
                  agents={agents ?? []}
                  bots={bots ?? []}
                />
                {note}
                {advanced}
              </>
            )}
          </fieldset>
        </CreateFlow>
      </div>
    );
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex max-h-[92dvh] flex-col gap-0 overflow-hidden p-0 sm:max-w-2xl">
        <DialogHeader className="px-5 py-4 pe-11">
          <DialogTitle>{t('schedules.edit')}</DialogTitle>
          <DialogDescription>
            {workflowOwned
              ? t('schedules.workflowReadonly')
              : t('schedules.editorDescription')}
          </DialogDescription>
        </DialogHeader>

        <Tabs
          value={editTab}
          onValueChange={setEditTab}
          className="min-h-0 flex-1 gap-0"
        >
          {!workflowOwned && !preserved && (
            <TabsList className="mx-5 mb-4 max-w-[calc(100%-2.5rem)] shrink-0 justify-start overflow-x-auto">
              <TabsTrigger value="basic">
                {t('schedules.sections.when')}
              </TabsTrigger>
              <TabsTrigger value="what">
                {t('schedules.sections.what')}
              </TabsTrigger>
            </TabsList>
          )}
          <TabsContent
            value="basic"
            className="min-h-0 space-y-5 overflow-y-auto px-5 pb-5"
          >
            {name}
            {workflowOwned ? (
              <div className="rounded-(--lb-radius-card) bg-muted/75 p-4 text-sm">
                <ActionSummary task={task} resources={resources} />
                <Button asChild variant="outline" size="sm" className="mt-3">
                  <Link to={`/home/workflows?id=${task.owner_ref}`}>
                    <ExternalLink className="size-4" />
                    {t('schedules.openWorkflow')}
                  </Link>
                </Button>
              </div>
            ) : (
              <>
                {preserved && (
                  <div className="rounded-(--lb-radius-card) bg-muted/75 p-4 text-sm">
                    <ActionSummary task={task} resources={resources} />
                    {task.action_type !== 'workflow' && (
                      <p className="mt-2 text-xs text-muted-foreground">
                        {task.owner_type === 'conversation'
                          ? t('schedules.reminderManaged')
                          : t('schedules.actionManaged')}
                      </p>
                    )}
                  </div>
                )}
                {cadence}
                {note}
                {advanced}
              </>
            )}
          </TabsContent>
          {!workflowOwned && !preserved && (
            <TabsContent
              value="what"
              className="min-h-0 space-y-5 overflow-y-auto px-5 pt-1 pb-5"
            >
              {action}
            </TabsContent>
          )}
        </Tabs>

        <DialogFooter className="flex-row flex-wrap items-center justify-end border-t border-border/70 px-5 py-4 sm:justify-end">
          <p
            className="me-auto text-sm text-destructive empty:hidden"
            role="status"
          >
            {showProblem && problem && !actionError && !nameError
              ? t(problem)
              : ''}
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
