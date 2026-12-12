import type { IDynamicFormItemSchema } from '@/app/infra/entities/form/dynamic';

export type DynamicFormSaveValueSpec = Pick<
  IDynamicFormItemSchema,
  'default' | 'name' | 'type'
>;

const ARRAY_FIELD_TYPES = new Set([
  'array[string]',
  'array[file]',
  'knowledge-base-multi-selector',
  'resources-selector',
  'rich-tools-selector',
  'tools-selector',
  'session-multi-selector',
]);

const STRING_FIELD_TYPES = new Set([
  'string',
  'text',
  'select',
  'llm-model-selector',
  'embedding-model-selector',
  'rerank-model-selector',
  'asr-model-selector',
  'tts-model-selector',
  'knowledge-base-selector',
  'bot-selector',
  'session-selector',
]);

const INTEGER_FIELD_TYPES = new Set(['integer', 'int']);
const FLOAT_FIELD_TYPES = new Set(['float', 'number']);
const BOOLEAN_FIELD_TYPES = new Set(['boolean', 'bool']);

// Same shapes as the backend plugin config coercion. Fractional integers and
// non-finite numbers stay unchanged instead of being truncated or becoming
// NaN/Infinity. Underscores and hex prefixes are not numeric literals here.
const INTEGER_TEXT = /^[+-]?(?:\d+|\d+\.0+)$/;
const FLOAT_TEXT = /^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/;
const MAX_NUMERIC_TEXT = 10000;

function coerceInteger(value: unknown): number | undefined {
  if (typeof value === 'number') {
    if (!Number.isFinite(value) || !Number.isInteger(value)) return undefined;
    return value;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (
      trimmed.length === 0 ||
      trimmed.length > MAX_NUMERIC_TEXT ||
      !INTEGER_TEXT.test(trimmed)
    ) {
      return undefined;
    }
    const parsed = Number(trimmed);
    if (!Number.isSafeInteger(parsed)) return undefined;
    return parsed;
  }
  return undefined;
}

function coerceFloat(value: unknown): number | undefined {
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return undefined;
    return value;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (
      trimmed.length === 0 ||
      trimmed.length > MAX_NUMERIC_TEXT ||
      !FLOAT_TEXT.test(trimmed)
    ) {
      return undefined;
    }
    const parsed = Number(trimmed);
    if (!Number.isFinite(parsed)) return undefined;
    return parsed;
  }
  return undefined;
}

function coerceBoolean(value: unknown): boolean | undefined {
  if (typeof value === 'boolean') return value;
  if (typeof value === 'string') {
    const lowered = value.trim().toLowerCase();
    if (lowered === 'true') return true;
    if (lowered === 'false') return false;
  }
  return undefined;
}

/**
 * Coerce empty dynamic-form defaults into controlled React values.
 * Metadata from older adapters and runners can omit `default`; inputs must
 * still receive a stable value from their first render.
 */
export function normalizeDynamicFormFieldValue(
  spec: DynamicFormSaveValueSpec,
  value: unknown,
): unknown {
  if (spec.name === 'mcp-resources' || ARRAY_FIELD_TYPES.has(spec.type)) {
    return Array.isArray(value) ? value : [];
  }
  if (BOOLEAN_FIELD_TYPES.has(spec.type)) {
    // A missing value becomes a controlled switch. An invalid value, such as
    // a list, is kept so it is not saved as a different boolean.
    if (value == null) return false;
    return coerceBoolean(value) ?? value;
  }
  if (INTEGER_FIELD_TYPES.has(spec.type)) {
    return coerceInteger(value) ?? value;
  }
  if (FLOAT_FIELD_TYPES.has(spec.type)) {
    return coerceFloat(value) ?? value;
  }
  if (STRING_FIELD_TYPES.has(spec.type)) {
    return typeof value === 'string' ? value : '';
  }
  if (spec.type === 'model-fallback-selector') {
    if (value != null && typeof value === 'object' && !Array.isArray(value)) {
      const objectValue = value as Record<string, unknown>;
      return {
        primary:
          typeof objectValue.primary === 'string' ? objectValue.primary : '',
        fallbacks: Array.isArray(objectValue.fallbacks)
          ? objectValue.fallbacks.filter(
              (fallback): fallback is string => typeof fallback === 'string',
            )
          : [],
        reasoning:
          objectValue.reasoning != null &&
          typeof objectValue.reasoning === 'object' &&
          !Array.isArray(objectValue.reasoning)
            ? Object.fromEntries(
                Object.entries(objectValue.reasoning).filter(
                  (entry): entry is [string, string] =>
                    typeof entry[1] === 'string',
                ),
              )
            : {},
      };
    }
    return {
      primary: typeof value === 'string' ? value : '',
      fallbacks: [],
      reasoning: {},
    };
  }
  if (spec.type === 'prompt-editor') {
    return Array.isArray(value) ? value : [{ role: 'system', content: '' }];
  }
  return value;
}

const reasoningLevels = new Set([
  'provider_default',
  'disabled',
  'enabled',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
]);

function normalizeModelFallbackValue(value: unknown): {
  primary: string;
  fallbacks: string[];
  reasoning: Record<string, string>;
} {
  const raw =
    value != null && typeof value === 'object' && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : {};
  const primary =
    typeof raw.primary === 'string'
      ? raw.primary
      : typeof value === 'string'
        ? value
        : '';
  const fallbacks = Array.isArray(raw.fallbacks)
    ? raw.fallbacks.filter(
        (fallback): fallback is string => typeof fallback === 'string',
      )
    : [];
  const selectedModels = new Set([primary, ...fallbacks].filter(Boolean));
  const rawReasoning =
    raw.reasoning != null &&
    typeof raw.reasoning === 'object' &&
    !Array.isArray(raw.reasoning)
      ? (raw.reasoning as Record<string, unknown>)
      : {};
  const reasoning = Object.fromEntries(
    Object.entries(rawReasoning).filter(
      ([modelUuid, level]) =>
        selectedModels.has(modelUuid) &&
        typeof level === 'string' &&
        reasoningLevels.has(level),
    ),
  ) as Record<string, string>;

  return { primary, fallbacks, reasoning };
}

/**
 * Build the value snapshot emitted to parent forms for persistence.
 * Single-line string fields trim surrounding whitespace. Integer, float, and
 * boolean fields, including the manifest aliases `int`, `number`, and `bool`,
 * are coerced so a value previously saved as a string is stored as a number
 * or boolean. Other field types preserve their original values.
 */
export function normalizeDynamicFormValuesForSave(
  specs: readonly DynamicFormSaveValueSpec[],
  formValues: Record<string, unknown>,
): Record<string, unknown> {
  return specs.reduce<Record<string, unknown>>((values, spec) => {
    const value = formValues[spec.name] ?? spec.default;
    if (spec.type === 'model-fallback-selector') {
      values[spec.name] = normalizeModelFallbackValue(value);
    } else if (INTEGER_FIELD_TYPES.has(spec.type)) {
      values[spec.name] = coerceInteger(value) ?? value;
    } else if (FLOAT_FIELD_TYPES.has(spec.type)) {
      values[spec.name] = coerceFloat(value) ?? value;
    } else if (BOOLEAN_FIELD_TYPES.has(spec.type)) {
      values[spec.name] = coerceBoolean(value) ?? value;
    } else {
      values[spec.name] =
        spec.type === 'string' && typeof value === 'string'
          ? value.trim()
          : value;
    }
    return values;
  }, {});
}
