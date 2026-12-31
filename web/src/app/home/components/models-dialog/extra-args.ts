import type { ExtraArg } from './types';

type JsonContainer = Record<string, unknown> | unknown[];
type ExtraArgValue = string | number | boolean | JsonContainer;

export const emptyJson = { object: '{}', array: '[]' };

export function parseJsonExtraArg(
  type: 'object' | 'array',
  raw: string,
): JsonContainer | undefined {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw.trim() || emptyJson[type]);
  } catch {
    return undefined;
  }
  if (type === 'array') return Array.isArray(parsed) ? parsed : undefined;
  if (parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)) {
    return parsed as Record<string, unknown>;
  }
}

export function convertExtraArgsToObject(
  args: ExtraArg[],
): Record<string, ExtraArgValue> {
  const obj: Record<string, ExtraArgValue> = {};
  args.forEach((arg) => {
    if (!arg.key.trim()) return;
    if (arg.type === 'number') {
      obj[arg.key] = Number(arg.value);
    } else if (arg.type === 'boolean') {
      obj[arg.key] = arg.value === 'true';
    } else if (arg.type === 'object' || arg.type === 'array') {
      const parsed = parseJsonExtraArg(arg.type, arg.value);
      if (parsed === undefined) {
        throw new Error(
          `Extra parameter "${arg.key}" must be a JSON ${arg.type}`,
        );
      }
      obj[arg.key] = parsed;
    } else {
      obj[arg.key] = arg.value;
    }
  });
  return obj;
}

export function convertExtraArgsToArray(extraArgs?: object): ExtraArg[] {
  if (!extraArgs) return [];
  return Object.entries(extraArgs).map(([key, value]) => {
    let type: ExtraArg['type'] = 'string';
    let stringValue: string;
    if (typeof value === 'number') {
      type = 'number';
      stringValue = String(value);
    } else if (typeof value === 'boolean') {
      type = 'boolean';
      stringValue = String(value);
    } else if (value !== null && typeof value === 'object') {
      type = Array.isArray(value) ? 'array' : 'object';
      stringValue = JSON.stringify(value, null, 2);
    } else {
      stringValue = String(value);
    }
    return { key, type, value: stringValue };
  });
}
