import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import i18n from 'i18next';
import {
  AlertTriangle,
  BookOpen,
  Check,
  Info,
  Loader2,
  MessageCircle,
  ShieldAlert,
  SlidersHorizontal,
  Users,
} from 'lucide-react';

import { httpClient } from '@/app/infra/http';
import { extractI18nObject } from '@/i18n/I18nProvider';
import type { KnowledgeBase } from '@/app/infra/entities/api';
import type { WizardScenarioAnswers } from '@/app/infra/entities/api';
import type {
  OnboardingScenario,
  OnboardingScenarioPreview,
  OnboardingScenarioRequest,
} from '@/app/infra/entities/onboarding';
import {
  SessionMultiSelector,
  SessionSelector,
} from '@/app/home/components/session-select/SessionSelect';
import {
  invalidateSessionCandidates,
  useSessionCandidates,
} from '@/app/home/components/session-select/useSessionCandidates';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Skeleton } from '@/components/ui/skeleton';
import { Textarea } from '@/components/ui/textarea';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { cn } from '@/lib/utils';

import { BotProfileCard } from './bot-profile';
import { OwnerArt, SCENARIO_TEXT, ScenarioArt } from './scenario-art';

/** ``custom`` skips the scenario step: only the platform and the model are set up. */
export const CUSTOM_SCENARIO = 'custom';

export function useOnboardingScenarios() {
  const [scenarios, setScenarios] = useState<OnboardingScenario[] | null>(null);
  const [error, setError] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let alive = true;
    setError(false);
    httpClient
      .getOnboardingScenarios()
      .then((res) => alive && setScenarios(res.scenarios))
      .catch(() => {
        if (!alive) return;
        setScenarios([]);
        setError(true);
      });
    return () => {
      alive = false;
    };
  }, [attempt]);
  return { scenarios, error, retry: () => setAttempt((n) => n + 1) };
}

function ChatTypeIcons({ types }: { types: OnboardingScenario['chat_types'] }) {
  const { t } = useTranslation();
  return (
    <span className="flex items-center gap-1 text-muted-foreground">
      {types.map((type) => {
        const Icon = type === 'person' ? MessageCircle : Users;
        const name = t(
          type === 'person'
            ? 'wizard.scenario.chatPerson'
            : 'wizard.scenario.chatGroup',
        );
        return (
          <span
            key={type}
            title={name}
            className="inline-flex items-center gap-0.5 rounded-full bg-muted px-1.5 py-0.5 text-[11px] font-normal"
          >
            <Icon className="size-3" />
            {name}
          </span>
        );
      })}
    </span>
  );
}

// ---------------------------------------------------------------------------
// Step: choose a scenario
// ---------------------------------------------------------------------------

export function StepScenario({
  scenarios,
  loadError,
  onRetry,
  selected,
  onSelect,
  assistantHint,
}: {
  scenarios: OnboardingScenario[] | null;
  loadError: boolean;
  onRetry: () => void;
  selected: string | null;
  onSelect: (id: string) => void;
  assistantHint?: ReactNode;
}) {
  const { t } = useTranslation();
  const chosen = scenarios?.find((scenario) => scenario.id === selected);
  const cardClass =
    'group h-auto w-full flex-col items-stretch justify-start gap-0 overflow-hidden rounded-xl border p-0 text-left whitespace-normal shadow-none transition-[box-shadow,border-color] hover:bg-transparent hover:shadow-sm data-[state=on]:border-[#2288ee] data-[state=on]:bg-transparent data-[state=on]:text-foreground data-[state=on]:shadow-none data-[state=on]:ring-2 data-[state=on]:ring-[#2288ee]/20';

  return (
    <div className="mx-auto max-w-4xl space-y-6">
      <div className="text-center">
        <h2 className="text-xl font-semibold">{t('wizard.scenario.title')}</h2>
        <p className="text-sm text-muted-foreground mt-1">
          {t('wizard.scenario.description')}
        </p>
      </div>

      {loadError && (
        <div className="flex items-center gap-3 rounded-md border border-amber-200 bg-amber-50 px-4 py-3 text-sm dark:border-amber-800 dark:bg-amber-950/30">
          <AlertTriangle className="size-4 shrink-0 text-amber-600" />
          <span className="flex-1">{t('wizard.scenario.loadError')}</span>
          <Button variant="outline" size="sm" onClick={onRetry}>
            {t('common.retry')}
          </Button>
        </div>
      )}

      <ToggleGroup
        type="single"
        value={selected ?? ''}
        onValueChange={(value) => value && onSelect(value)}
        aria-label={t('wizard.scenario.title')}
        variant="outline"
        spacing={3}
        className="grid w-full grid-cols-1 items-stretch gap-4 sm:grid-cols-2"
      >
        {scenarios === null
          ? Array.from({ length: 4 }, (_, i) => (
              <Skeleton key={i} className="h-60 w-full rounded-xl" />
            ))
          : scenarios.map((scenario) => {
              const label = extractI18nObject(scenario.label);
              return (
                <ToggleGroupItem
                  key={scenario.id}
                  value={scenario.id}
                  aria-label={label}
                  data-testid={`wizard-scenario-${scenario.id}`}
                  className={cardClass}
                >
                  <ScenarioArt id={scenario.id} className="h-28 sm:h-32" />
                  <span className="flex items-start gap-3 px-4 py-3.5">
                    <span className="min-w-0 flex-1 space-y-1">
                      <span className="flex items-center gap-2">
                        <span className="text-[15px] font-semibold text-foreground">
                          {label}
                        </span>
                        <ChatTypeIcons types={scenario.chat_types} />
                      </span>
                      <span className="block text-sm font-normal leading-relaxed text-muted-foreground">
                        {extractI18nObject(scenario.description)}
                      </span>
                    </span>
                    <span
                      aria-hidden
                      className="mt-1 grid size-5 shrink-0 place-items-center rounded-full border transition-colors group-data-[state=on]:border-[#2288ee] group-data-[state=on]:bg-[#2288ee]"
                    >
                      <Check className="size-3 text-white opacity-0 group-data-[state=on]:opacity-100" />
                    </span>
                  </span>
                </ToggleGroupItem>
              );
            })}
        <ToggleGroupItem
          value={CUSTOM_SCENARIO}
          aria-label={t('wizard.scenario.customTitle')}
          data-testid="wizard-scenario-custom"
          className={cn(
            cardClass,
            'flex-row items-center gap-3 px-4 py-3 sm:col-span-2',
          )}
        >
          <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-muted text-muted-foreground">
            <SlidersHorizontal className="size-4" />
          </span>
          <span className="min-w-0 flex-1 space-y-0.5">
            <span className="block text-sm font-medium text-foreground">
              {t('wizard.scenario.customTitle')}
            </span>
            <span className="block text-xs font-normal text-muted-foreground">
              {t('wizard.scenario.customDescription')}
            </span>
          </span>
          <span
            aria-hidden
            className="grid size-5 shrink-0 place-items-center rounded-full border transition-colors group-data-[state=on]:border-[#2288ee] group-data-[state=on]:bg-[#2288ee]"
          >
            <Check className="size-3 text-white opacity-0 group-data-[state=on]:opacity-100" />
          </span>
        </ToggleGroupItem>
      </ToggleGroup>

      {/* What the chosen one sets up; same height whatever is chosen. */}
      <div
        data-testid="wizard-scenario-highlights"
        className="flex min-h-12 flex-wrap items-center justify-center gap-x-5 gap-y-2 rounded-lg bg-muted/40 px-4 py-3 text-sm"
      >
        {chosen ? (
          chosen.highlights.map((highlight, index) => (
            <span key={index} className="flex items-center gap-1.5">
              <Check
                className={cn('size-4 shrink-0', SCENARIO_TEXT[chosen.id])}
              />
              {extractI18nObject(highlight)}
            </span>
          ))
        ) : (
          <span className="text-muted-foreground">
            {selected === CUSTOM_SCENARIO
              ? t('wizard.scenario.customDescription')
              : t('wizard.scenario.pickHint')}
          </span>
        )}
      </div>

      {assistantHint}
    </div>
  );
}

/** Shown on the bot step when the scenario needs the owner's private chat. */
export function OwnerMessageHint() {
  const { t } = useTranslation();
  return (
    <div
      data-testid="wizard-owner-hint"
      className="flex items-center gap-4 rounded-xl border bg-card p-3 pr-4"
    >
      <OwnerArt className="h-16 w-auto shrink-0" />
      <div className="min-w-0 text-sm">
        <p className="font-medium">{t('wizard.scenario.ownerHintTitle')}</p>
        <p className="text-muted-foreground mt-0.5">
          {t('wizard.scenario.ownerHintDescription')}
        </p>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Step: answer the scenario's questions and review the preview
// ---------------------------------------------------------------------------

export function missingScenarioInput(
  scenario: OnboardingScenario,
  value: WizardScenarioAnswers,
): boolean {
  if (scenario.requires.owner_binding && !value.owner_session_id) return true;
  return scenario.questions.some(
    (question) =>
      question.required && !(value.answers[question.key] ?? '').trim(),
  );
}

export function scenarioRequest(
  scenario: OnboardingScenario,
  value: WizardScenarioAnswers,
  botUuid: string,
  pipelineUuid: string,
): OnboardingScenarioRequest {
  const answers = Object.fromEntries(
    scenario.questions.map((question) => [
      question.key,
      (value.answers[question.key] ?? question.default ?? '').trim(),
    ]),
  );
  return {
    bot_uuid: botUuid,
    pipeline_uuid: pipelineUuid,
    answers,
    // The prompt is written in the language the bot is being set up in.
    language: i18n.language.replace('-', '_'),
    ...(scenario.requires.owner_binding && value.owner_session_id
      ? { owner_session_id: value.owner_session_id }
      : {}),
    ...(scenario.requires.group_allowlist && value.group_session_ids?.length
      ? { group_session_ids: value.group_session_ids }
      : {}),
    ...(scenario.requires.knowledge_base !== 'none' &&
    value.knowledge_base_uuids?.length
      ? { knowledge_base_uuids: value.knowledge_base_uuids }
      : {}),
  };
}

/** Whether the preview grants operations that can delete or overwrite resources. */
export function previewHasDangerous(preview: OnboardingScenarioPreview | null) {
  return Boolean(preview?.summary.some((item) => item.kind === 'dangerous'));
}

function useKnowledgeBases(enabled: boolean) {
  const [bases, setBases] = useState<KnowledgeBase[] | null>(null);
  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    httpClient
      .getKnowledgeBases()
      .then((res) => alive && setBases(res.bases ?? []))
      .catch(() => alive && setBases([]));
    return () => {
      alive = false;
    };
  }, [enabled]);
  return bases;
}

function Field({
  label,
  hint,
  required,
  children,
  htmlFor,
}: {
  label: string;
  hint?: string;
  required?: boolean;
  children: ReactNode;
  htmlFor?: string;
}) {
  const { t } = useTranslation();
  return (
    <div className="space-y-1.5">
      <Label htmlFor={htmlFor} className="text-sm">
        {label}
        {!required && (
          <span className="font-normal text-muted-foreground">
            {t('wizard.scenario.optional')}
          </span>
        )}
      </Label>
      {children}
      {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
    </div>
  );
}

export type ScenarioPreviewState =
  | { status: 'incomplete' }
  | { status: 'loading' }
  | { status: 'ready'; preview: OnboardingScenarioPreview }
  | { status: 'error'; message: string };

export function StepScenarioSetup({
  scenario,
  botUuid,
  pipelineUuid,
  value,
  onChange,
  previewState,
  onPreviewStateChange,
  acknowledged,
  onAcknowledgedChange,
}: {
  scenario: OnboardingScenario;
  botUuid: string;
  pipelineUuid: string;
  value: WizardScenarioAnswers;
  onChange: (value: WizardScenarioAnswers) => void;
  previewState: ScenarioPreviewState;
  onPreviewStateChange: (state: ScenarioPreviewState) => void;
  acknowledged: boolean;
  onAcknowledgedChange: (value: boolean) => void;
}) {
  const { t } = useTranslation();
  const label = extractI18nObject(scenario.label);
  const usesKnowledge = scenario.requires.knowledge_base !== 'none';
  const bases = useKnowledgeBases(usesKnowledge);

  // The owner is whoever sent the private test message; pick the latest one.
  const owners = useSessionCandidates({
    botUuids: [botUuid],
    types: ['person'],
    enabled: scenario.requires.owner_binding,
  });
  const valueRef = useRef(value);
  valueRef.current = value;
  useEffect(() => {
    invalidateSessionCandidates();
  }, []);
  useEffect(() => {
    const latest = owners.known[0];
    if (
      scenario.requires.owner_binding &&
      latest &&
      !valueRef.current.owner_session_id
    )
      onChange({ ...valueRef.current, owner_session_id: latest.session });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [owners.known, scenario.requires.owner_binding]);

  const setAnswer = (key: string, answer: string) =>
    onChange({ ...value, answers: { ...value.answers, [key]: answer } });

  // Preview whenever the inputs settle; it writes nothing.
  const requestKey = JSON.stringify(
    scenarioRequest(scenario, value, botUuid, pipelineUuid),
  );
  const incomplete = missingScenarioInput(scenario, value);
  const onPreviewRef = useRef(onPreviewStateChange);
  onPreviewRef.current = onPreviewStateChange;
  useEffect(() => {
    if (incomplete) {
      onPreviewRef.current({ status: 'incomplete' });
      return;
    }
    let alive = true;
    onPreviewRef.current({ status: 'loading' });
    const timer = window.setTimeout(() => {
      httpClient
        .previewOnboardingScenario(scenario.id, JSON.parse(requestKey))
        .then(
          (preview) =>
            alive && onPreviewRef.current({ status: 'ready', preview }),
        )
        .catch((error: { code?: unknown; msg?: string }) => {
          if (!alive) return;
          onPreviewRef.current({
            status: 'error',
            message: previewErrorMessage(t, scenario, error),
          });
        });
    }, 400);
    return () => {
      alive = false;
      window.clearTimeout(timer);
    };
  }, [requestKey, incomplete, scenario, t]);

  const preview = previewState.status === 'ready' ? previewState.preview : null;
  const dangerous = previewHasDangerous(preview);

  return (
    <div className="mx-auto max-w-5xl space-y-6">
      <div className="text-center">
        <h2 className="text-xl font-semibold">
          {t('wizard.scenario.setupTitle', { scenario: label })}
        </h2>
        <p className="text-sm text-muted-foreground mt-1">
          {t('wizard.scenario.setupDescription')}
        </p>
      </div>

      <div className="grid grid-cols-1 items-start gap-6 lg:grid-cols-2">
        <div className="space-y-5 rounded-lg border bg-card p-4 sm:p-5">
          {scenario.requires.owner_binding && (
            <Field
              label={t('wizard.scenario.ownerLabel')}
              hint={
                owners.known.length === 0 && !owners.loading
                  ? t('wizard.scenario.ownerEmpty')
                  : t('wizard.scenario.ownerHint')
              }
              required
            >
              <SessionSelector
                value={value.owner_session_id ?? ''}
                onChange={(session) =>
                  onChange({ ...value, owner_session_id: session || undefined })
                }
                botUuids={[botUuid]}
                types={['person']}
                ariaLabel={t('wizard.scenario.ownerLabel')}
                placeholder={t('wizard.scenario.ownerPlaceholder')}
              />
            </Field>
          )}

          {scenario.questions.map((question) => {
            const id = `wizard-scenario-${question.key}`;
            const answer =
              value.answers[question.key] ?? question.default ?? '';
            const placeholder = question.placeholder
              ? extractI18nObject(question.placeholder)
              : undefined;
            return (
              <Field
                key={question.key}
                label={extractI18nObject(question.label)}
                // Preset labels carry their own "optional" wording.
                required
                htmlFor={id}
              >
                {question.type === 'textarea' ? (
                  <Textarea
                    id={id}
                    value={answer}
                    placeholder={placeholder}
                    onChange={(event) =>
                      setAnswer(question.key, event.target.value)
                    }
                    rows={4}
                  />
                ) : question.type === 'select' && question.options?.length ? (
                  <Select
                    value={answer}
                    onValueChange={(next) => setAnswer(question.key, next)}
                  >
                    <SelectTrigger id={id} className="w-full">
                      <SelectValue placeholder={placeholder} />
                    </SelectTrigger>
                    <SelectContent>
                      {question.options.map((option) => (
                        <SelectItem key={option.value} value={option.value}>
                          {extractI18nObject(option.label)}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                ) : (
                  <Input
                    id={id}
                    value={answer}
                    placeholder={placeholder}
                    onChange={(event) =>
                      setAnswer(question.key, event.target.value)
                    }
                  />
                )}
              </Field>
            );
          })}

          {scenario.requires.group_allowlist && (
            <Field
              label={t('wizard.scenario.groupsLabel')}
              hint={t('wizard.scenario.groupsHint')}
            >
              <SessionMultiSelector
                value={value.group_session_ids ?? []}
                onChange={(groups) =>
                  onChange({ ...value, group_session_ids: groups })
                }
                botUuids={[botUuid]}
                types={['group']}
                addLabel={t('wizard.scenario.groupsAdd')}
              />
            </Field>
          )}

          {usesKnowledge && (
            <Field
              label={t('wizard.scenario.knowledgeLabel')}
              required={false}
              hint={
                bases?.length === 0
                  ? t('wizard.scenario.knowledgeEmpty')
                  : scenario.requires.knowledge_base === 'recommended'
                    ? t('wizard.scenario.knowledgeRecommended')
                    : undefined
              }
            >
              {bases === null ? (
                <Skeleton className="h-9 w-full" />
              ) : bases.length > 0 ? (
                <div className="divide-y rounded-md border">
                  {bases.map((base) => {
                    const uuid = base.uuid ?? '';
                    const checked =
                      value.knowledge_base_uuids?.includes(uuid) ?? false;
                    return (
                      <label
                        key={uuid}
                        className="flex cursor-pointer items-center gap-3 px-3 py-2 text-sm"
                      >
                        <Checkbox
                          checked={checked}
                          onCheckedChange={(next) =>
                            onChange({
                              ...value,
                              knowledge_base_uuids: next
                                ? [...(value.knowledge_base_uuids ?? []), uuid]
                                : (value.knowledge_base_uuids ?? []).filter(
                                    (item) => item !== uuid,
                                  ),
                            })
                          }
                        />
                        <BookOpen className="size-4 shrink-0 text-muted-foreground" />
                        <span className="min-w-0 truncate">{base.name}</span>
                      </label>
                    );
                  })}
                </div>
              ) : null}
            </Field>
          )}

          {scenario.questions.length === 0 &&
            !scenario.requires.owner_binding &&
            !usesKnowledge &&
            !scenario.requires.group_allowlist && (
              <p className="text-sm text-muted-foreground">
                {t('wizard.scenario.noQuestions')}
              </p>
            )}
        </div>

        <ScenarioPreviewPanel
          scenario={scenario}
          state={previewState}
          groups={value.group_session_ids ?? []}
          knowledgeCount={value.knowledge_base_uuids?.length ?? 0}
        />
      </div>

      {dangerous && (
        <label
          data-testid="wizard-scenario-acknowledge"
          className="flex cursor-pointer items-start gap-3 rounded-md border border-amber-200 bg-amber-50 px-4 py-3 text-sm dark:border-amber-800 dark:bg-amber-950/30"
        >
          <Checkbox
            className="mt-0.5"
            checked={acknowledged}
            onCheckedChange={(next) => onAcknowledgedChange(next === true)}
          />
          <span>{t('wizard.scenario.dangerAcknowledge')}</span>
        </label>
      )}
    </div>
  );
}

function previewErrorMessage(
  t: (key: string, options?: Record<string, unknown>) => string,
  scenario: OnboardingScenario,
  error: { code?: unknown; msg?: string },
): string {
  switch (error.code) {
    case 'owner_session_required':
      return t('wizard.scenario.errors.owner');
    case 'invalid_group_sessions':
      return t('wizard.scenario.errors.groups');
    case 'scenario_answer_required': {
      const question = scenario.questions.find((q) => q.key === error.msg);
      return t('wizard.scenario.errors.answer', {
        field: question ? extractI18nObject(question.label) : error.msg,
      });
    }
    default:
      return error.msg || t('wizard.scenario.errors.generic');
  }
}

/** Plain-language list of what applying will change. */
function ScenarioPreviewPanel({
  scenario,
  state,
  groups,
  knowledgeCount,
}: {
  scenario: OnboardingScenario;
  state: ScenarioPreviewState;
  groups: string[];
  knowledgeCount: number;
}) {
  const { t } = useTranslation();
  return (
    <div
      data-testid="wizard-scenario-preview"
      className="space-y-3 lg:sticky lg:top-2"
    >
      <div className="flex items-center gap-2">
        <h3 className="text-sm font-medium">
          {t('wizard.scenario.previewTitle')}
        </h3>
        {state.status === 'loading' && (
          <Loader2 className="size-4 animate-spin text-muted-foreground" />
        )}
      </div>
      {state.status === 'incomplete' && (
        <p className="text-sm text-muted-foreground">
          {t('wizard.scenario.previewIncomplete')}
        </p>
      )}
      {state.status === 'error' && (
        <p className="flex items-start gap-2 text-sm text-destructive">
          <AlertTriangle className="mt-0.5 size-4 shrink-0" />
          {state.message}
        </p>
      )}
      {state.status === 'loading' && (
        <div className="space-y-2">
          <Skeleton className="h-4 w-3/4" />
          <Skeleton className="h-4 w-2/3" />
          <Skeleton className="h-4 w-1/2" />
        </div>
      )}
      {state.status === 'ready' && (
        <BotProfileCard
          scenario={scenario}
          preview={state.preview}
          groups={groups}
          knowledgeCount={knowledgeCount}
        />
      )}
    </div>
  );
}

export function ScenarioSummaryList({
  scenario,
  preview,
  groups,
  knowledgeCount,
}: {
  scenario: OnboardingScenario;
  preview: Pick<OnboardingScenarioPreview, 'summary'> &
    Partial<OnboardingScenarioPreview>;
  groups: string[];
  knowledgeCount: number;
}) {
  const { t } = useTranslation();
  const facts = useMemo(() => {
    const lines: { key: string; text: string; tone?: 'danger' }[] = [];
    for (const [index, item] of preview.summary.entries()) {
      // Highlights repeat the scenario card; keep the concrete items.
      if (item.kind === 'scenario') continue;
      lines.push({
        key: `${item.kind}-${index}`,
        text: extractI18nObject(item.detail),
        tone: item.kind === 'dangerous' ? 'danger' : undefined,
      });
    }
    const ops = preview.extensions_preferences?.workspace_operations;
    if (ops && ops.length === 0)
      lines.push({
        key: 'no-ops',
        text: t('wizard.scenario.factNoOperations'),
      });
    else if (ops)
      lines.push({
        key: 'ops',
        text: t('wizard.scenario.factOperations', { count: ops.length }),
      });
    const policy = preview.message_policy;
    if (
      scenario.chat_types.includes('group') &&
      policy?.trigger?.['group-respond-rules']?.at
    )
      lines.push({ key: 'at', text: t('wizard.scenario.factGroupAt') });
    if (groups.length > 0)
      lines.push({
        key: 'groups',
        text: t('wizard.scenario.factGroupsOnly', { count: groups.length }),
      });
    if (knowledgeCount > 0)
      lines.push({
        key: 'kb',
        text: t('wizard.scenario.factKnowledge', { count: knowledgeCount }),
      });
    if (
      preview.pipeline_config?.onboarding &&
      (preview.pipeline_config.onboarding as { knowledge_only?: boolean })
        .knowledge_only
    )
      lines.push({
        key: 'kb-only',
        text: t('wizard.scenario.factKnowledgeOnly'),
      });
    return lines;
  }, [preview, scenario, groups, knowledgeCount, t]);

  return (
    <div className="space-y-3">
      <ul className="space-y-2">
        {facts.map((fact) => (
          <li key={fact.key} className="flex items-start gap-2 text-sm">
            {fact.tone === 'danger' ? (
              <ShieldAlert className="mt-0.5 size-4 shrink-0 text-amber-600" />
            ) : (
              <Check className="mt-0.5 size-4 shrink-0 text-green-600" />
            )}
            <span>{fact.text}</span>
          </li>
        ))}
      </ul>
      {(preview.warnings?.length ?? 0) > 0 && (
        <ul className="space-y-1.5 border-t pt-3">
          {preview.warnings!.map((warning, index) => (
            <li
              key={index}
              className="flex items-start gap-2 text-xs text-muted-foreground"
            >
              <Info className="mt-0.5 size-3.5 shrink-0" />
              {extractI18nObject(warning)}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
