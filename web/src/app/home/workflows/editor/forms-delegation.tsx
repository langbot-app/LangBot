import { useTranslation } from 'react-i18next';
import { Input } from '@/components/ui/input';
import DelegationList from './delegation/DelegationList';
import DelegationScope from './delegation/DelegationScope';
import { upstreamSteps } from '../lib/flow';
import { useEditor } from './EditorContext';
import {
  BotSelect,
  Field,
  OptionSelect,
  ProcessorSelect,
  useFieldError,
} from './fields';
import { str, type FormProps } from './forms';
import TemplateField from './TemplateField';

function FixedList({
  name,
  step,
  config,
  set,
}: FormProps & {
  name: 'input_files' | 'reply_files';
}) {
  const error = useFieldError(step.id)(name);
  return (
    <DelegationList
      name={name}
      value={str(config[name])}
      onChange={(text) => set({ [name]: text })}
      error={error}
    />
  );
}

export function DispatchForm(props: FormProps) {
  const { step, config, set } = props;
  const { t } = useTranslation();
  const { resources } = useEditor();
  const error = useFieldError(step.id);
  return (
    <>
      <p className="rounded-md bg-muted/60 px-3 py-2 text-xs leading-relaxed text-muted-foreground">
        {t('workflows.issues.dispatch_message_only')}{' '}
        {t('workflows.delegation.approval')}
      </p>
      <Field label={t('workflows.handoff.agent')} error={error('target_uuid')}>
        <ProcessorSelect
          value={str(config.target_uuid)}
          invalid={Boolean(error('target_uuid'))}
          placeholder={t('workflows.handoff.pick')}
          onChange={(target_uuid) => set({ target_uuid })}
          groups={[
            {
              heading: t('workflows.handoff.agent'),
              items: resources.processors
                .filter((item) => item.kind === 'agent' && item.uuid)
                .map((item) => ({
                  value: str(item.uuid),
                  kind: item.kind,
                  name: item.name,
                  emoji: item.emoji,
                })),
            },
          ]}
        />
      </Field>
      <Field label={t('workflows.triggers.bot')} error={error('bot_uuid')}>
        <BotSelect
          value={str(config.bot_uuid)}
          onChange={(bot_uuid) => {
            if (bot_uuid !== config.bot_uuid)
              set({ bot_uuid, allowed_chats: '', allowed_senders: '' });
          }}
        />
      </Field>
      <DelegationScope
        botId={str(config.bot_uuid)}
        chats={str(config.allowed_chats)}
        senders={str(config.allowed_senders)}
        invalid={Boolean(error('allowed_chats') || error('allowed_senders'))}
        onChange={(allowed_chats, allowed_senders) =>
          set({ allowed_chats, allowed_senders })
        }
      />
      <Field
        label={t('workflows.call.text')}
        hint={t('workflows.call.textHint')}
        error={error('text')}
      >
        <TemplateField
          stepId={step.id}
          multiline
          value={str(config.text)}
          onChange={(text) => set({ text })}
          placeholder={t('workflows.handoff.textPlaceholder')}
          ariaLabel={t('workflows.call.text')}
        />
      </Field>
      <FixedList name="input_files" {...props} />
      <Field label={t('workflows.delegation.ttl')} error={error('ttl_seconds')}>
        <Input
          type="number"
          min={1}
          max={3600}
          placeholder="300"
          aria-label={t('workflows.delegation.ttl')}
          value={
            typeof config.ttl_seconds === 'number' ? config.ttl_seconds : ''
          }
          onChange={(event) =>
            set({
              ttl_seconds: event.target.value
                ? Number(event.target.value)
                : undefined,
            })
          }
        />
      </Field>
    </>
  );
}

export function ReceiptForm(props: FormProps) {
  const { step, config, set } = props;
  const { t } = useTranslation();
  const { graph } = useEditor();
  const error = useFieldError(step.id);
  const action = str(config.action) || 'wait';
  const sources = upstreamSteps(graph, step.id)
    .filter((node) => node.type === 'dispatch_agent')
    .map((node) => ({
      value: node.id,
      label: node.name ? `${node.name} · ${node.id}` : node.id,
    }));
  return (
    <>
      <Field
        label={t('workflows.steps.dispatch_agent')}
        error={error('dispatch_id')}
        hint={
          sources.length
            ? undefined
            : t('workflows.issues.invalid_dispatch_source')
        }
      >
        <OptionSelect
          value={str(config.dispatch_id)}
          options={sources}
          ariaLabel={t('workflows.steps.dispatch_agent')}
          placeholder={t('workflows.delegation.source')}
          onChange={(dispatch_id) => set({ dispatch_id })}
        />
      </Field>
      <Field label={t('workflows.delegation.action')} error={error('action')}>
        <OptionSelect
          value={action}
          ariaLabel={t('workflows.delegation.action')}
          options={['wait', 'check', 'cancel'].map((value) => ({
            value,
            label: t(`workflows.delegation.${value}`),
          }))}
          onChange={(value) => set({ action: value, reply_files: '' })}
        />
      </Field>
      {action === 'wait' && (
        <>
          <FixedList name="reply_files" {...props} />
          <p className="text-xs text-muted-foreground">
            {t('workflows.delegation.publication')}
          </p>
        </>
      )}
    </>
  );
}
