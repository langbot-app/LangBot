import { useTranslation } from 'react-i18next';
import { useEditor } from './EditorContext';
import { paramChoice, paramEntities, paramLabel } from './params';
import { Field, OptionSelect } from './fields';
import { ChoiceSelect, str } from './forms';
import TemplateField from './TemplateField';

interface Param {
  type?: string;
  description?: string;
  enum?: unknown[];
  const?: unknown;
  default?: unknown;
  anyOf?: Param[];
}

export interface ParamSchema {
  properties?: Record<string, Param>;
  required?: string[];
}

/** The part of an optional parameter that says what it takes. */
function shape(param: Param): Param {
  const known = param.type || param.enum || param.const !== undefined;
  if (known || !param.anyOf) return param;
  return param.anyOf.find((item) => item.type !== 'null') ?? param;
}

const YES_NO = [
  { value: 'true', label: 'workflows.types.yes' },
  { value: 'false', label: 'workflows.types.no' },
];

/** Parameters described by a schema, each as a field that takes variables. */
export default function ParamFields({
  stepId,
  schema,
  params,
  onChange,
}: {
  stepId: string;
  schema: ParamSchema;
  params: Record<string, unknown>;
  onChange: (params: Record<string, unknown>) => void;
}) {
  const { t } = useTranslation();
  const { resources, workflowId } = useEditor();
  return (
    <>
      {Object.entries(schema.properties ?? {}).map(([key, raw]) => {
        const param = shape(raw);
        const value = str(params[key]);
        const write = (next: string) => onChange({ ...params, [key]: next });
        const name = paramLabel(key, t);
        const label = schema.required?.includes(key)
          ? name
          : `${name} (${t('workflows.platform.optional')})`;
        const choices = param.enum?.map((item) => ({
          value: String(item),
          label: paramChoice(key, String(item)),
        }));
        const things = paramEntities(key, resources).filter(
          (item) => key !== 'workflow_uuid' || item.value !== workflowId,
        );
        // Ids are picked by name; telling where to look them up is of no use.
        const hint = things.length
          ? undefined
          : (raw.description ?? param.description);
        // A variable wired into the field stays a variable.
        const literal = !value.includes('{{');
        return (
          <Field key={key} label={label} hint={hint}>
            {literal && (choices || param.type === 'boolean') ? (
              <ChoiceSelect
                choices={choices ?? YES_NO}
                value={value}
                onChange={write}
              />
            ) : literal &&
              things.length > 0 &&
              (!value || things.some((item) => item.value === value)) ? (
              <OptionSelect
                value={value}
                placeholder={t('workflows.form.choose')}
                ariaLabel={name}
                onChange={write}
                options={things}
              />
            ) : (
              <TemplateField
                stepId={stepId}
                multiline={
                  param.type === 'object' ||
                  param.type === 'array' ||
                  ['text', 'value', 'content', 'query'].includes(key)
                }
                value={value}
                onChange={write}
                placeholder={
                  param.type === 'array'
                    ? t('workflows.tool.arrayHint')
                    : param.type === 'object'
                      ? '{ }'
                      : undefined
                }
                ariaLabel={name}
              />
            )}
          </Field>
        );
      })}
    </>
  );
}
