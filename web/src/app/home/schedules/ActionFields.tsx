import { useTranslation } from 'react-i18next';
import { Check } from 'lucide-react';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import { Textarea } from '@/components/ui/textarea';
import { cn } from '@/lib/utils';
import type { Agent, Bot } from '@/app/infra/entities/api';
import {
  BotOption,
  ProcessorOption,
} from '@/app/home/components/entity-select/EntityOptions';
import { type ScheduleDraft } from './helpers';
import { SessionSelector } from '@/app/home/components/session-select/SessionSelect';
import { splitSession } from '@/app/home/components/session-select/session-value';
import { ACTION_ICONS, Choice, Field } from './parts';
import ProactiveNotice from '@/app/home/components/proactive/ProactiveNotice';

const KINDS = ['conversation', 'bot_message', 'agent'] as const;

type Set = <K extends keyof ScheduleDraft>(
  key: K,
  value: ScheduleDraft[K],
) => void;

export function ActionKinds({
  draft,
  set,
}: {
  draft: ScheduleDraft;
  set: Set;
}) {
  const { t } = useTranslation();
  return (
    <div
      role="radiogroup"
      aria-label={t('schedules.action')}
      className="grid gap-2 sm:grid-cols-3"
    >
      {KINDS.map((type) => {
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
              'flex cursor-pointer items-start gap-3 rounded-(--lb-radius-card) border p-3 text-left transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring',
              active
                ? 'border-ring bg-(--lb-selection) shadow-(--lb-shadow-selected-card)'
                : 'hover:bg-muted/50',
            )}
          >
            <Icon
              className={cn(
                'mt-0.5 size-4 shrink-0',
                active ? 'text-(--lb-link)' : 'text-muted-foreground',
              )}
            />
            <span className="min-w-0 wrap-anywhere">
              <span className="flex items-center gap-1.5 text-sm font-medium">
                {t(`schedules.kinds.${type}.title`)}
                {active && (
                  <Check
                    aria-hidden
                    className="size-4 shrink-0 text-(--lb-link)"
                  />
                )}
              </span>
              <span className="block text-xs text-muted-foreground">
                {t(`schedules.kinds.${type}.hint`)}
              </span>
            </span>
          </button>
        );
      })}
    </div>
  );
}

/** "What to do" for schedules created on this page. */
export default function ActionFields({
  draft,
  set,
  agents,
  bots,
  canGroup,
  showKinds = true,
}: {
  draft: ScheduleDraft;
  set: Set;
  agents: Agent[];
  bots: Bot[];
  canGroup: boolean;
  showKinds?: boolean;
}) {
  const { t } = useTranslation();
  const inChat = draft.action_type !== 'agent';
  const agentOptions = agents
    .filter(
      (agent) => agent.kind === 'agent' || agent.kind === 'event_processor',
    )
    .map((agent) => ({
      value: agent.uuid || '',
      label: (
        <ProcessorOption
          kind={agent.kind}
          emoji={agent.emoji}
          name={agent.name}
        />
      ),
    }));
  const agentPicker = (
    <Field label={t('schedules.agent')}>
      <Choice
        label={t('schedules.agent')}
        value={draft.agent_uuid}
        onChange={(value) => set('agent_uuid', value)}
        placeholder={t('schedules.selectAgent')}
        options={agentOptions}
      />
    </Field>
  );

  return (
    <>
      {showKinds && <ActionKinds draft={draft} set={set} />}

      {inChat && (
        <div className="grid gap-4 rounded-lg border bg-muted/20 p-4">
          <Field label={t('schedules.bot')}>
            {bots.length ? (
              <Choice
                label={t('schedules.bot')}
                value={draft.bot_uuid}
                onChange={(value) => set('bot_uuid', value)}
                placeholder={t('schedules.selectBot')}
                options={bots.map((bot) => ({
                  value: bot.uuid || '',
                  label: <BotOption bot={bot} />,
                }))}
              />
            ) : (
              <p className="text-sm text-muted-foreground">
                {t('schedules.noBots')}
              </p>
            )}
          </Field>
          <ProactiveNotice
            adapter={bots.find((bot) => bot.uuid === draft.bot_uuid)?.adapter}
            className="-mt-2"
          />
          <Field
            label={
              draft.action_type === 'conversation'
                ? t('schedules.inChat')
                : t('schedules.sendTo')
            }
            hint={t('schedules.targetHint')}
          >
            <SessionSelector
              ariaLabel={t('schedules.targetId')}
              botUuids={draft.bot_uuid ? [draft.bot_uuid] : []}
              value={
                draft.target_id ? `${draft.target_type}_${draft.target_id}` : ''
              }
              onChange={(value) => {
                const target = splitSession(value);
                if (target) set('target_type', target.type);
                set('target_id', target?.id ?? '');
              }}
            />
          </Field>
        </div>
      )}

      {draft.action_type === 'conversation' && (
        <>
          <Field
            label={t('schedules.handledBy')}
            hint={
              draft.processor_mode === 'route'
                ? t('schedules.handledByRouteHint')
                : undefined
            }
          >
            <Choice
              label={t('schedules.handledBy')}
              value={draft.processor_mode}
              onChange={(value) =>
                set('processor_mode', value as ScheduleDraft['processor_mode'])
              }
              options={[
                { value: 'route', label: t('schedules.handledByRoute') },
                { value: 'agent', label: t('schedules.handledByAgent') },
              ]}
            />
          </Field>
          {draft.processor_mode === 'agent' && agentPicker}
        </>
      )}
      {draft.action_type === 'agent' && agentPicker}
      {draft.action_type === 'agent' && canGroup && (
        <Field
          label={t('schedules.sandboxGroup')}
          htmlFor="schedule-sandbox-group"
          hint={t('schedules.sandboxGroupHint')}
        >
          <Input
            id="schedule-sandbox-group"
            value={draft.sandbox_group}
            onChange={(event) => set('sandbox_group', event.target.value)}
            autoComplete="off"
            spellCheck={false}
          />
        </Field>
      )}

      {draft.action_type === 'bot_message' ? (
        <Field label={t('schedules.message')} htmlFor="schedule-message">
          <Textarea
            id="schedule-message"
            rows={4}
            value={draft.message}
            placeholder={t('schedules.messagePlaceholder')}
            onChange={(event) => set('message', event.target.value)}
          />
        </Field>
      ) : (
        <Field
          label={t('schedules.prompt')}
          htmlFor="schedule-prompt"
          hint={
            draft.action_type === 'conversation'
              ? t('schedules.instructionHint')
              : t('schedules.backgroundHint')
          }
        >
          <Textarea
            id="schedule-prompt"
            rows={4}
            value={draft.prompt_template}
            placeholder={
              draft.action_type === 'conversation'
                ? t('schedules.instructionPlaceholder')
                : t('schedules.promptPlaceholder')
            }
            onChange={(event) => set('prompt_template', event.target.value)}
          />
        </Field>
      )}

      {draft.action_type === 'conversation' && (
        <label className="flex items-center justify-between gap-4 rounded-lg border p-3">
          <span>
            <span className="block text-sm font-medium">
              {t('schedules.allowSkip')}
            </span>
            <span className="block text-xs text-muted-foreground">
              {t('schedules.allowSkipHint')}
            </span>
          </span>
          <Switch
            checked={draft.allow_skip}
            onCheckedChange={(value) => set('allow_skip', value)}
            aria-label={t('schedules.allowSkip')}
          />
        </label>
      )}
    </>
  );
}
