import { useTranslation } from 'react-i18next';
import { Checkbox } from '@/components/ui/checkbox';
import {
  ClearableInput,
  ClearableTextarea,
} from '@/components/ui/clearable-input';
import { Label } from '@/components/ui/label';
import { cleanName } from '../lib/template';
import { OptionSelect } from './fields';
import { RowList, str } from './forms';

type Row = Record<string, unknown>;

/** What a model is asked to fill in. */
export default function FieldsEditor({
  fields,
  onChange,
  minRows = 1,
}: {
  fields: Row[];
  onChange: (fields: Row[]) => void;
  minRows?: number;
}) {
  const { t } = useTranslation();
  const update = (index: number, patch: Row) =>
    onChange(
      fields.map((row, i) => (i === index ? { ...row, ...patch } : row)),
    );
  return (
    <RowList
      rows={fields}
      minRows={minRows}
      addLabel={t('workflows.extract.add')}
      onAdd={() =>
        onChange([...fields, { key: '', description: '', type: 'text' }])
      }
      onRemove={(index) => onChange(fields.filter((_, i) => i !== index))}
      render={(row, index) => {
        const type = str(row.type) || 'text';
        return (
          <>
            <div className="grid grid-cols-[minmax(0,1fr)_112px] gap-2">
              <ClearableInput
                value={str(row.key)}
                placeholder={t('workflows.extract.keyPlaceholder')}
                aria-label={t('workflows.extract.keyPlaceholder')}
                onChange={(event) =>
                  update(index, { key: cleanName(event.target.value) })
                }
              />
              <OptionSelect
                value={type}
                ariaLabel={t('workflows.types.label')}
                onChange={(value) => update(index, { type: value })}
                options={['text', 'number', 'boolean', 'choice', 'list'].map(
                  (value) => ({
                    value,
                    label: t(
                      `workflows.types.${value === 'choice' ? 'choiceOf' : value}`,
                    ),
                  }),
                )}
              />
            </div>
            {type === 'choice' && (
              <ClearableTextarea
                rows={1}
                className="field-sizing-content min-h-9 resize-none py-1.5"
                value={str(row.options)}
                placeholder={t('workflows.extract.optionsPlaceholder')}
                aria-label={t('workflows.extract.optionsPlaceholder')}
                onChange={(event) =>
                  update(index, { options: event.target.value })
                }
              />
            )}
            {type === 'number' && (
              <div className="grid grid-cols-2 gap-2">
                {(['min', 'max'] as const).map((limit) => (
                  <ClearableInput
                    key={limit}
                    type="number"
                    value={
                      row[limit] === undefined || row[limit] === null
                        ? ''
                        : String(row[limit])
                    }
                    placeholder={t(`workflows.extract.${limit}`)}
                    aria-label={t(`workflows.extract.${limit}`)}
                    onChange={(event) =>
                      update(index, {
                        [limit]:
                          event.target.value === ''
                            ? undefined
                            : Number(event.target.value),
                      })
                    }
                  />
                ))}
              </div>
            )}
            <ClearableTextarea
              rows={1}
              className="field-sizing-content min-h-9 resize-none py-1.5"
              value={str(row.description)}
              placeholder={t('workflows.extract.descriptionPlaceholder')}
              onChange={(event) =>
                update(index, { description: event.target.value })
              }
            />
            <Label className="flex items-center gap-2 text-xs font-normal text-muted-foreground">
              <Checkbox
                checked={row.required === true}
                onCheckedChange={(checked) =>
                  update(index, { required: checked === true })
                }
              />
              {t('workflows.extract.required')}
            </Label>
          </>
        );
      }}
    />
  );
}
