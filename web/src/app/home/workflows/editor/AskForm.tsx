import { useTranslation } from 'react-i18next';
import { ClearableInput } from '@/components/ui/clearable-input';
import { Field, OptionSelect, useFieldError } from './fields';
import FieldsEditor from './FieldsEditor';
import { RowList, rowsOf, str, type FormProps } from './forms';
import TemplateField from './TemplateField';

const MINUTES = ['1', '5', '10', '30', '60', '360', '1440'];

/** Ask with buttons or a form, and continue with the answer. */
export default function AskForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const error = useFieldError(step.id);
  const form = config.mode === 'form';
  const options = rowsOf(config.options);
  const nextOption = () => {
    let index = options.length + 1;
    while (options.some((row) => row.id === `o${index}`)) index += 1;
    return { id: `o${index}`, label: '' };
  };
  return (
    <>
      <Field label={t('workflows.ask.text')} error={error('text')}>
        <TemplateField
          stepId={step.id}
          multiline
          value={str(config.text)}
          onChange={(text) => set({ text })}
          invalid={Boolean(error('text'))}
          ariaLabel={t('workflows.ask.text')}
        />
      </Field>
      <Field label={t('workflows.ask.mode')}>
        <OptionSelect
          value={form ? 'form' : 'choice'}
          ariaLabel={t('workflows.ask.mode')}
          onChange={(mode) =>
            set(
              mode === 'form'
                ? {
                    mode,
                    options: [
                      { id: 'submitted', label: t('workflows.ask.submitted') },
                    ],
                    fields: rowsOf(config.fields).length
                      ? config.fields
                      : [{ key: '', description: '', type: 'text' }],
                  }
                : {
                    mode,
                    options: [
                      { id: 'o1', label: '' },
                      { id: 'o2', label: '' },
                    ],
                  },
            )
          }
          options={['choice', 'form'].map((value) => ({
            value,
            label: t(`workflows.ask.modes.${value}`),
          }))}
        />
      </Field>
      {form ? (
        <Field
          label={t('workflows.ask.fields')}
          hint={t('workflows.ask.fieldsHint')}
          error={error('fields')}
        >
          <FieldsEditor
            fields={rowsOf(config.fields)}
            onChange={(fields) => set({ fields })}
          />
        </Field>
      ) : (
        <Field
          label={t('workflows.ask.options')}
          hint={t('workflows.ask.optionsHint')}
          error={error('options')}
        >
          <RowList
            rows={options}
            addLabel={t('workflows.ask.add')}
            onAdd={() => set({ options: [...options, nextOption()] })}
            onRemove={(index) =>
              set({ options: options.filter((_, i) => i !== index) })
            }
            render={(row, index) => (
              <ClearableInput
                value={str(row.label)}
                placeholder={t('workflows.ask.optionPlaceholder')}
                aria-label={t('workflows.ask.optionPlaceholder')}
                onChange={(event) =>
                  set({
                    options: options.map((item, i) =>
                      i === index
                        ? { ...item, label: event.target.value }
                        : item,
                    ),
                  })
                }
              />
            )}
          />
        </Field>
      )}
      <Field label={t('workflows.ask.responders')}>
        <OptionSelect
          value={config.responders === 'any' ? 'any' : 'actor'}
          ariaLabel={t('workflows.ask.responders')}
          onChange={(responders) => set({ responders })}
          options={['actor', 'any'].map((value) => ({
            value,
            label: t(`workflows.ask.who.${value}`),
          }))}
        />
      </Field>
      <Field
        label={t('workflows.ask.timeout')}
        hint={t('workflows.ask.timeoutHint')}
      >
        <OptionSelect
          value={String(config.timeout ?? 10)}
          ariaLabel={t('workflows.ask.timeout')}
          onChange={(value) => set({ timeout: Number(value) })}
          options={MINUTES.map((value) => ({
            value,
            label:
              Number(value) < 60
                ? t('workflows.ask.minutes', { count: Number(value) })
                : t('workflows.ask.hours', { count: Number(value) / 60 }),
          }))}
        />
      </Field>
      <p className="text-xs text-muted-foreground">{t('workflows.ask.note')}</p>
    </>
  );
}
