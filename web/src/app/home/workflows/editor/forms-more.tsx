import { useTranslation } from 'react-i18next';
import { Plus, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
  ClearableInput,
  ClearableTextarea,
} from '@/components/ui/clearable-input';
import { useEditor } from './EditorContext';
import {
  Field,
  KnowledgeBaseSelect,
  ListInput,
  ModelSelect,
  OptionSelect,
  useFieldError,
} from './fields';
import { Advanced, PairRow, str, type FormProps } from './forms';
import TemplateField from './TemplateField';
import RenderTemplateEditor from '@/app/home/components/render/RenderTemplateEditor';

const num = (value: unknown, fallback = '') =>
  typeof value === 'number' ? String(value) : fallback;

export function KnowledgeForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const { resources } = useEditor();
  const error = useFieldError(step.id);
  return (
    <>
      <Field label={t('workflows.knowledge.base')} error={error('kb_uuid')}>
        {resources.knowledgeBases.length ? (
          <KnowledgeBaseSelect
            value={str(config.kb_uuid)}
            invalid={Boolean(error('kb_uuid'))}
            onChange={(value) => set({ kb_uuid: value })}
          />
        ) : (
          <p className="rounded-(--lb-radius-button) bg-muted/70 px-3 py-2 text-sm text-muted-foreground">
            {t('workflows.knowledge.none')}
          </p>
        )}
      </Field>
      <Field label={t('workflows.knowledge.query')} error={error('query')}>
        <TemplateField
          stepId={step.id}
          value={str(config.query)}
          onChange={(value) => set({ query: value })}
        />
      </Field>
      <Field
        label={t('workflows.knowledge.topK')}
        hint={t('workflows.knowledge.topKHint')}
      >
        <Input
          type="number"
          min={1}
          max={20}
          value={num(config.top_k, '5')}
          onChange={(event) => set({ top_k: Number(event.target.value) || 5 })}
        />
      </Field>
    </>
  );
}

export function RandomForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const error = useFieldError(step.id);
  const mode = str(config.mode) || 'pick';
  const items = Array.isArray(config.items) ? (config.items as string[]) : [];
  return (
    <>
      <Field
        label={t('workflows.random.mode')}
        hint={t(`workflows.random.modeHint.${mode}`)}
      >
        <OptionSelect
          value={mode}
          onChange={(value) =>
            set({
              mode: value,
              ...(value === 'seeded_pick' && !config.seed
                ? { seed: '{{ trigger.sender_id }}' }
                : {}),
              ...(value === 'number' && config.min === undefined
                ? { min: 1, max: 100 }
                : {}),
            })
          }
          options={['pick', 'seeded_pick', 'number'].map((value) => ({
            value,
            label: t(`workflows.random.modes.${value}`),
          }))}
        />
      </Field>
      {mode === 'number' ? (
        <div className="grid grid-cols-2 gap-3">
          <Field label={t('workflows.random.min')}>
            <Input
              type="number"
              value={num(config.min, '1')}
              onChange={(event) => set({ min: Number(event.target.value) })}
            />
          </Field>
          <Field label={t('workflows.random.max')}>
            <Input
              type="number"
              value={num(config.max, '100')}
              onChange={(event) => set({ max: Number(event.target.value) })}
            />
          </Field>
        </div>
      ) : (
        <Field
          label={t('workflows.random.items')}
          hint={t('workflows.random.itemsHint')}
          error={error('items')}
        >
          <div className="space-y-2">
            {items.map((item, index) => (
              <div key={index} className="flex gap-1.5">
                <TemplateField
                  className="min-w-0 flex-1"
                  stepId={step.id}
                  value={item}
                  onChange={(value) =>
                    set({
                      items: items.map((current, i) =>
                        i === index ? value : current,
                      ),
                    })
                  }
                />
                {items.length > 1 && (
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="size-9 shrink-0 text-muted-foreground"
                    onClick={() =>
                      set({ items: items.filter((_, i) => i !== index) })
                    }
                  >
                    <Trash2 className="size-3.5" />
                  </Button>
                )}
              </div>
            ))}
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="w-full border-dashed"
              onClick={() => set({ items: [...items, ''] })}
            >
              <Plus className="size-4" />
              {t('workflows.random.add')}
            </Button>
          </div>
        </Field>
      )}
      {mode === 'seeded_pick' && (
        <Field
          label={t('workflows.random.seed')}
          hint={t('workflows.random.seedHint')}
        >
          <TemplateField
            stepId={step.id}
            value={str(config.seed)}
            onChange={(value) => set({ seed: value })}
          />
        </Field>
      )}
    </>
  );
}

export function HistoryForm({ config, set }: FormProps) {
  const { t } = useTranslation();
  return (
    <>
      <Field label={t('workflows.history.scope')}>
        <OptionSelect
          value={str(config.scope) || 'conversation'}
          onChange={(value) => set({ scope: value })}
          options={['conversation', 'group'].map((value) => ({
            value,
            label: t(`workflows.history.scopes.${value}`),
          }))}
        />
      </Field>
      <div className="grid grid-cols-2 gap-3">
        <Field label={t('workflows.history.limit')}>
          <Input
            type="number"
            min={1}
            max={1000}
            value={num(config.limit, '50')}
            onChange={(event) =>
              set({
                limit: Math.min(
                  1000,
                  Math.max(1, Number(event.target.value) || 50),
                ),
              })
            }
          />
        </Field>
        <Field label={t('workflows.history.sinceHours')}>
          <ClearableInput
            type="number"
            min={1}
            value={num(config.since_hours)}
            placeholder={t('workflows.history.noLimit')}
            onChange={(event) =>
              set({
                since_hours:
                  event.target.value === ''
                    ? undefined
                    : Number(event.target.value),
              })
            }
          />
        </Field>
      </div>
      <p className="text-xs text-muted-foreground">
        {t('workflows.history.hint')}
      </p>
    </>
  );
}

export function CodeForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const error = useFieldError(step.id);
  const inputs = Object.entries(
    (config.inputs as Record<string, string>) ?? {},
  );
  const outputs = Array.isArray(config.outputs)
    ? (config.outputs as unknown[]).filter(
        (key): key is string => typeof key === 'string',
      )
    : [];
  const setInputs = (entries: [string, string][]) =>
    set({ inputs: Object.fromEntries(entries) });
  return (
    <>
      <Field
        label={t('workflows.code.inputs')}
        hint={t('workflows.code.inputsHint')}
      >
        <div className="space-y-2">
          {inputs.map(([key, value], index) => (
            <PairRow
              key={index}
              name={
                <ClearableInput
                  className="font-mono"
                  value={key}
                  placeholder="name"
                  onChange={(event) => {
                    const next = [...inputs];
                    next[index] = [
                      event.target.value.replace(/[^\w]/g, ''),
                      value,
                    ];
                    setInputs(next);
                  }}
                />
              }
              onRemove={() => setInputs(inputs.filter((_, i) => i !== index))}
            >
              <TemplateField
                stepId={step.id}
                value={value}
                onChange={(next) => {
                  const entries = [...inputs];
                  entries[index] = [key, next];
                  setInputs(entries);
                }}
              />
            </PairRow>
          ))}
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="w-full border-dashed"
            onClick={() =>
              setInputs([...inputs, [`x${inputs.length + 1}`, '']])
            }
          >
            <Plus className="size-4" />
            {t('workflows.code.addInput')}
          </Button>
        </div>
      </Field>
      <Field
        label={t('workflows.code.code')}
        hint={t('workflows.code.codeHint')}
        error={error('code')}
      >
        <ClearableTextarea
          rows={10}
          spellCheck={false}
          className="font-mono text-xs leading-5"
          value={str(config.code)}
          placeholder={'total = int(inputs["x1"]) * 2\nreturn {"total": total}'}
          onChange={(event) => set({ code: event.target.value })}
        />
      </Field>
      <Field
        label={t('workflows.code.outputs')}
        hint={t('workflows.code.outputsHint')}
      >
        <ListInput
          className="font-mono"
          value={outputs}
          placeholder="total message"
          clean={(key) => key.replace(/[^\w]/g, '')}
          onChange={(keys) => set({ outputs: keys })}
        />
      </Field>
    </>
  );
}

export function TtsForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const error = useFieldError(step.id);
  return (
    <>
      <Field label={t('workflows.form.model')} error={error('model_uuid')}>
        <ModelSelect
          kind="tts"
          value={str(config.model_uuid)}
          onChange={(value) => set({ model_uuid: value })}
          invalid={Boolean(error('model_uuid'))}
        />
      </Field>
      <Field label={t('workflows.tts.text')} error={error('text')}>
        <TemplateField
          stepId={step.id}
          multiline
          value={str(config.text)}
          onChange={(value) => set({ text: value })}
        />
      </Field>
      <p className="text-xs text-muted-foreground">{t('workflows.tts.hint')}</p>
      <Advanced>
        <Field
          label={t('workflows.tts.voice')}
          hint={t('workflows.tts.voiceHint')}
        >
          <ClearableInput
            value={str(config.voice)}
            placeholder={t('workflows.form.default')}
            onChange={(event) =>
              set({ voice: event.target.value || undefined })
            }
          />
        </Field>
      </Advanced>
    </>
  );
}

export function AsrForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const error = useFieldError(step.id);
  return (
    <>
      <Field label={t('workflows.form.model')} error={error('model_uuid')}>
        <ModelSelect
          kind="asr"
          value={str(config.model_uuid)}
          onChange={(value) => set({ model_uuid: value })}
          invalid={Boolean(error('model_uuid'))}
        />
      </Field>
      <Field
        label={t('workflows.asr.voice')}
        hint={t('workflows.asr.voiceHint')}
        error={error('voice')}
      >
        <TemplateField
          stepId={step.id}
          value={str(config.voice)}
          onChange={(value) => set({ voice: value })}
        />
      </Field>
    </>
  );
}

/** Optional image and voice attached to a reply or a send. */
export function Attachments({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const build = (patch: Record<string, unknown>) => {
    const next = { ...config, ...patch };
    const text = str(next.text);
    const image = str(next.image);
    const voice = str(next.voice);
    const content =
      image || voice
        ? [
            ...(text ? [{ type: 'text', text }] : []),
            ...(image ? [{ type: 'image', ref: image }] : []),
            ...(voice ? [{ type: 'voice', ref: voice }] : []),
          ]
        : undefined;
    set({ ...patch, content });
  };
  return (
    <Advanced>
      <Field
        label={t('workflows.reply.image')}
        hint={t('workflows.reply.imageHint')}
      >
        <TemplateField
          stepId={step.id}
          value={str(config.image)}
          onChange={(value) => build({ image: value })}
          placeholder="https://"
        />
      </Field>
      <Field
        label={t('workflows.reply.voice')}
        hint={t('workflows.reply.voiceHint')}
      >
        <TemplateField
          stepId={step.id}
          value={str(config.voice)}
          onChange={(value) => build({ voice: value })}
        />
      </Field>
    </Advanced>
  );
}

/** Renders text (as a Markdown card) or HTML into images for a later reply. */
export function ConvertForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const error = useFieldError(step.id);
  const mode = str(config.mode) || 'text_image';
  return (
    <>
      <Field label={t('workflows.convert.mode')}>
        <OptionSelect
          value={mode}
          ariaLabel={t('workflows.convert.mode')}
          onChange={(value) => set({ mode: value, template: '' })}
          options={['text_image', 'html'].map((value) => ({
            value,
            label: t(`workflows.convert.modes.${value}`),
          }))}
        />
      </Field>
      <Field
        label={t(
          mode === 'html'
            ? 'workflows.convert.inputHtml'
            : 'workflows.convert.inputText',
        )}
        error={error('input')}
      >
        <TemplateField
          stepId={step.id}
          multiline
          value={str(config.input)}
          onChange={(value) => set({ input: value })}
        />
      </Field>
      <p className="text-xs text-muted-foreground">
        {t('workflows.convert.hint')}
      </p>
      <Advanced>
        <RenderTemplateEditor
          kind={mode === 'html' ? 'html' : 'card'}
          value={str(config.template)}
          onChange={(template) => set({ template: template || undefined })}
        />
        <Field
          label={t('workflows.convert.width')}
          hint={t('workflows.convert.widthHint')}
        >
          <Input
            type="number"
            min={1}
            max={2000}
            value={num(config.width)}
            placeholder="800"
            onChange={(event) =>
              set({
                width: event.target.value
                  ? Number(event.target.value)
                  : undefined,
              })
            }
          />
        </Field>
      </Advanced>
    </>
  );
}
