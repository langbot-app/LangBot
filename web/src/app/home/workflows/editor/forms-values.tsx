import { useTranslation } from 'react-i18next';
import { CornerDownRight } from 'lucide-react';
import { ClearableInput } from '@/components/ui/clearable-input';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { stepById, upstreamStarts } from '../lib/flow';
import { cleanName } from '../lib/template';
import { templateInfo } from '../lib/types';
import { useEditor } from './EditorContext';
import { Field, OptionSelect, useFieldError } from './fields';
import { ChoiceSelect, RowList, rowsOf, str, type FormProps } from './forms';
import { useStepTitle } from './summary';
import TemplateField from './TemplateField';

const YES_NO = [
  { value: 'true', label: 'workflows.types.yes' },
  { value: 'false', label: 'workflows.types.no' },
];

/** Constants: named values of this run. */
export function SetForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const { graph } = useEditor();
  const title = useStepTitle();
  const error = useFieldError(step.id);
  const items = rowsOf(config.items);
  const starts = new Set(upstreamStarts(graph, step.id).map(({ id }) => id));
  const update = (index: number, patch: Record<string, unknown>) =>
    set({
      items: items.map((row, i) => (i === index ? { ...row, ...patch } : row)),
    });
  /** Other steps of this flow giving the same name a value. */
  const others = (key: string) =>
    graph.nodes.filter(
      (other) =>
        other.id !== step.id &&
        other.type === 'set' &&
        key &&
        rowsOf(other.config.items).some((row) => row.key === key) &&
        upstreamStarts(graph, other.id).some(({ id }) => starts.has(id)),
    );
  return (
    <Field
      label={t('workflows.set.items')}
      hint={t('workflows.set.itemsHint')}
      error={error('items')}
    >
      <RowList
        rows={items}
        addLabel={t('workflows.set.add')}
        onAdd={() =>
          set({
            items: [
              ...items,
              {
                key: freshName(
                  items.map((row) => str(row.key)),
                  t('workflows.set.defaultName'),
                ),
                type: 'text',
                value: '',
              },
            ],
          })
        }
        onRemove={(index) =>
          set({ items: items.filter((_, i) => i !== index) })
        }
        render={(row, index) => {
          const type = str(row.type) || 'text';
          const shared = others(str(row.key));
          return (
            <>
              <div className="grid grid-cols-[minmax(0,1fr)_104px] gap-2">
                <ClearableInput
                  value={str(row.key)}
                  placeholder={t('workflows.set.namePlaceholder')}
                  aria-label={t('workflows.set.namePlaceholder')}
                  onChange={(event) =>
                    update(index, { key: cleanName(event.target.value) })
                  }
                />
                <OptionSelect
                  value={type}
                  ariaLabel={t('workflows.types.label')}
                  onChange={(value) =>
                    update(index, {
                      type: value,
                      value: value === 'boolean' ? 'true' : '',
                    })
                  }
                  options={['text', 'number', 'boolean'].map((value) => ({
                    value,
                    label: t(`workflows.types.${value}`),
                  }))}
                />
              </div>
              {type === 'boolean' ? (
                <ToggleGroup
                  type="single"
                  variant="outline"
                  size="sm"
                  value={str(row.value)}
                  onValueChange={(value) => value && update(index, { value })}
                >
                  {YES_NO.map((choice) => (
                    <ToggleGroupItem
                      key={choice.value}
                      value={choice.value}
                      className="px-4"
                    >
                      {t(choice.label)}
                    </ToggleGroupItem>
                  ))}
                </ToggleGroup>
              ) : (
                <TemplateField
                  stepId={step.id}
                  multiline={type === 'text'}
                  value={str(row.value)}
                  onChange={(value) => update(index, { value })}
                  placeholder={t(
                    type === 'number'
                      ? 'workflows.condition.rightNumber'
                      : 'workflows.set.valuePlaceholder',
                  )}
                  ariaLabel={t('workflows.ports.value')}
                />
              )}
              {shared.length > 0 && (
                <p
                  className="text-xs text-muted-foreground"
                  data-testid="shared-constant"
                >
                  {t('workflows.set.shared', {
                    names: shared
                      .map((other) => title(stepById(graph, other.id)!))
                      .join('、'),
                  })}
                </p>
              )}
            </>
          );
        }}
      />
    </Field>
  );
}

function freshName(taken: string[], base: string) {
  let name = base;
  for (let index = 2; taken.includes(name); index += 1)
    name = `${base}${index}`;
  return name;
}

const MODES = {
  common: ['map', 'default'],
  text: ['find', 'replace', 'trim', 'upper', 'lower', 'split', 'parse_json'],
  number: ['calc', 'round', 'number'],
  list: ['join', 'item', 'count'],
  time: ['date'],
};
const DATE_FORMATS = [
  '%Y-%m-%d %H:%M',
  '%Y-%m-%d',
  '%H:%M',
  '%m-%d',
  '%Y/%m/%d %H:%M:%S',
];

const STARTING: Record<string, Record<string, unknown>> = {
  find: { kind: 'phone' },
  map: { rows: [{ from: '', to: '' }] },
  calc: { op: 'add', by: '1' },
  round: { digits: '0' },
  item: { position: '1' },
  join: { separator: '、' },
  split: { separator: ',' },
  date: { format: DATE_FORMATS[0] },
};

/** Turn one value into another, one readable operation at a time. */
export function TransformForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const { graph } = useEditor();
  const error = useFieldError(step.id);
  const mode = str(config.mode) || 'map';
  const rows = rowsOf(config.rows);
  const info = templateInfo(graph, step.id, config.input);
  const choices = info.type === 'boolean' ? YES_NO : info.choices;
  const text = (key: string, label: string, placeholder?: string) => (
    <Field label={t(`workflows.transform.${label}`)}>
      <TemplateField
        stepId={step.id}
        value={str(config[key])}
        onChange={(value) => set({ [key]: value })}
        placeholder={placeholder}
        ariaLabel={t(`workflows.transform.${label}`)}
      />
    </Field>
  );
  return (
    <>
      <Field
        label={t('workflows.transform.mode')}
        hint={t(`workflows.transform.modeHint.${mode}`)}
      >
        <OptionSelect
          value={mode}
          ariaLabel={t('workflows.transform.mode')}
          onChange={(value) =>
            set({
              mode: value,
              ...Object.fromEntries(
                Object.entries(STARTING[value] ?? {}).filter(
                  ([key]) => config[key] === undefined || value !== 'map',
                ),
              ),
            })
          }
          options={Object.values(MODES)
            .flat()
            .map((value) => ({
              value,
              label: t(`workflows.transform.modes.${value}`),
            }))}
        />
      </Field>
      {mode !== 'date' && (
        <Field label={t('workflows.transform.input')} error={error('input')}>
          <TemplateField
            stepId={step.id}
            value={str(config.input)}
            invalid={Boolean(error('input'))}
            onChange={(value) => set({ input: value })}
            placeholder={t('workflows.condition.left')}
            ariaLabel={t('workflows.transform.input')}
          />
        </Field>
      )}
      {mode === 'map' && (
        <Field label={t('workflows.transform.rows')}>
          <RowList
            rows={rows}
            addLabel={t('workflows.transform.addRow')}
            onAdd={() => set({ rows: [...rows, { from: '', to: '' }] })}
            onRemove={(index) =>
              set({ rows: rows.filter((_, i) => i !== index) })
            }
            render={(row, index) => {
              const update = (patch: Record<string, unknown>) =>
                set({
                  rows: rows.map((item, i) =>
                    i === index ? { ...item, ...patch } : item,
                  ),
                });
              return (
                <div className="space-y-1.5">
                  {choices ? (
                    <ChoiceSelect
                      choices={choices}
                      value={str(row.from)}
                      onChange={(from) => update({ from })}
                    />
                  ) : (
                    <TemplateField
                      stepId={step.id}
                      value={str(row.from)}
                      onChange={(from) => update({ from })}
                      placeholder={t('workflows.transform.from')}
                      ariaLabel={t('workflows.transform.from')}
                    />
                  )}
                  <div className="flex items-start gap-2">
                    <CornerDownRight className="mt-2.5 size-4 shrink-0 text-muted-foreground" />
                    <TemplateField
                      stepId={step.id}
                      value={str(row.to)}
                      onChange={(to) => update({ to })}
                      placeholder={t('workflows.transform.to')}
                      ariaLabel={t('workflows.transform.to')}
                    />
                  </div>
                </div>
              );
            }}
          />
        </Field>
      )}
      {mode === 'map' &&
        text('fallback', 'otherwise', t('workflows.transform.keep'))}
      {mode === 'find' && (
        <>
          <Field label={t('workflows.transform.kind')}>
            <OptionSelect
              value={str(config.kind) || 'phone'}
              ariaLabel={t('workflows.transform.kind')}
              onChange={(kind) => set({ kind })}
              options={[
                'phone',
                'email',
                'url',
                'number',
                'date',
                'custom',
              ].map((value) => ({
                value,
                label: t(`workflows.transform.kinds.${value}`),
              }))}
            />
          </Field>
          {config.kind === 'custom' && text('pattern', 'pattern', '\\d{6}')}
          <Field label={t('workflows.transform.howMany')}>
            <OptionSelect
              value={config.all === true ? 'all' : 'first'}
              ariaLabel={t('workflows.transform.howMany')}
              onChange={(value) => set({ all: value === 'all' })}
              options={['first', 'all'].map((value) => ({
                value,
                label: t(`workflows.transform.many.${value}`),
              }))}
            />
          </Field>
        </>
      )}
      {mode === 'default' && text('fallback', 'fallback')}
      {mode === 'replace' && text('find', 'find')}
      {mode === 'replace' &&
        text('with', 'with', t('workflows.transform.nothing'))}
      {mode === 'split' && text('separator', 'separator', ',')}
      {mode === 'join' && text('separator', 'separator')}
      {mode === 'item' && text('position', 'position', '1')}
      {mode === 'round' && text('digits', 'digits', '0')}
      {mode === 'calc' && (
        <div className="grid grid-cols-[112px_minmax(0,1fr)] gap-2">
          <Field label={t('workflows.transform.op')}>
            <OptionSelect
              value={str(config.op) || 'add'}
              ariaLabel={t('workflows.transform.op')}
              onChange={(op) => set({ op })}
              options={['add', 'subtract', 'multiply', 'divide'].map(
                (value) => ({
                  value,
                  label: t(`workflows.transform.ops.${value}`),
                }),
              )}
            />
          </Field>
          {text('by', 'by')}
        </div>
      )}
      {mode === 'date' && (
        <Field label={t('workflows.transform.format')}>
          <OptionSelect
            value={str(config.format) || DATE_FORMATS[0]}
            ariaLabel={t('workflows.transform.format')}
            onChange={(format) => set({ format })}
            options={[
              ...DATE_FORMATS,
              ...(config.format && !DATE_FORMATS.includes(str(config.format))
                ? [str(config.format)]
                : []),
            ].map((value) => ({ value, label: sampleDate(value) }))}
          />
        </Field>
      )}
    </>
  );
}

/** The format shown on a date everyone can read. */
function sampleDate(format: string) {
  const parts: Record<string, string> = {
    '%Y': '2026',
    '%m': '12',
    '%d': '31',
    '%H': '18',
    '%M': '30',
    '%S': '00',
  };
  return format.replace(/%[YmdHMS]/g, (part) => parts[part]);
}
