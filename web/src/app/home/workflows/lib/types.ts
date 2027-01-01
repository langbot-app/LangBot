import type { WorkflowGraph, WorkflowStep } from '@/app/infra/entities/api';
import { writesMemory } from './catalog';
import { startsOf, stepById, triggerOf, upstreamSteps } from './flow';
import { matchKey, outputKeys, startOutputs } from './ports';
import { singleRef } from './template';

/** What a value is, in words people use. `any` is only known when it runs. */
export type ValueType =
  'text' | 'number' | 'boolean' | 'list' | 'object' | 'voice' | 'any';

/** A value that can only be one of these. */
export interface Choice {
  value: string;
  /** Translation key; the value itself when missing. */
  label?: string;
}

export interface ValueInfo {
  type: ValueType;
  choices?: Choice[];
}

type Row = Record<string, unknown>;

const rows = (value: unknown): Row[] =>
  Array.isArray(value)
    ? value.filter((row): row is Row => !!row && typeof row === 'object')
    : [];

const TEXT: ValueInfo = { type: 'text' };
const ANY: ValueInfo = { type: 'any' };
const DEPTH = 6;

const CHAT_TYPE: ValueInfo = {
  type: 'text',
  choices: ['group', 'private'].map((value) => ({
    value,
    label: `workflows.platform.chatTypes.${value}`,
  })),
};

const START: Record<string, ValueInfo> = {
  is_group: { type: 'boolean' },
  chat_type: CHAT_TYPE,
  images: { type: 'list' },
  voice: { type: 'voice' },
  args: { type: 'object' },
  event: { type: 'object' },
  payload: { type: 'object' },
  target: { type: 'object' },
};

const EVENT: Record<string, ValueInfo> = {
  is_add: { type: 'boolean' },
  is_kicked: { type: 'boolean' },
  duration: { type: 'number' },
  changed_fields: { type: 'list' },
  data: { type: 'object' },
  chat_type: ANY,
  feedback_type: ANY,
};

const OUTPUTS: Record<string, Record<string, ValueInfo>> = {
  agent_receipt: { output_artifact_ids: { type: 'list' } },
  extract: { ok: { type: 'boolean' } },
  knowledge: { chunks: { type: 'list' } },
  history: { messages: { type: 'list' }, count: { type: 'number' } },
  tts: { voice: { type: 'voice' } },
  convert: {
    images: { type: 'list' },
    width: { type: 'number' },
    height: { type: 'number' },
  },
  reply: { sent: { type: 'boolean' } },
  send: { sent: { type: 'boolean' } },
  ask: { answered: { type: 'boolean' } },
  http: { status: { type: 'number' }, json: ANY },
  platform: { result: ANY, 'result.member_count': { type: 'number' } },
  tool: { result: ANY },
  operation: { result: ANY },
};

/** What each conversion makes. */
const CONVERTED: Record<string, ValueType> = {
  split: 'list',
  count: 'number',
  number: 'number',
  round: 'number',
  calc: 'number',
  item: 'any',
  parse_json: 'any',
};

const literal = (value: unknown) =>
  typeof value === 'string' && value !== '' && !value.includes('{{');

/** What an output of a step is. */
export function outputInfo(
  graph: WorkflowGraph,
  step: WorkflowStep,
  key: string,
  depth = 0,
): ValueInfo {
  const config = step.config;
  if (depth > DEPTH) return ANY;
  if (writesMemory(step)) {
    const [, , ...name] = key.split('.');
    const items = rows(config.items).filter(
      (row) => String(row.key ?? '').split('.')[0] === name[0],
    );
    const item = items[items.length - 1];
    if (!item || String(item.key) !== name.join('.')) return ANY;
    if (step.type === 'set') {
      const type = (item.type as ValueType) || 'text';
      return type === 'text' ? constants(graph, name.join('.')) : { type };
    }
    if (item.op === 'increment') return { type: 'number' };
    if (item.op === 'append' || item.op === 'remove') return { type: 'list' };
    return templateInfo(graph, step.id, item.value, depth + 1);
  }
  switch (step.type) {
    case 'start':
      if (key.startsWith('event.')) return EVENT[key.slice(6)] ?? TEXT;
      if (key === 'event_type') {
        const events = (triggerOf(step).events as string[]) ?? [];
        return events.length > 1 && events.every((name) => !name.includes('*'))
          ? { type: 'text', choices: events.map((value) => ({ value })) }
          : TEXT;
      }
      return START[key] ?? TEXT;
    case 'classify':
      return {
        type: 'text',
        choices: [
          ...rows(config.categories)
            .map((row) => ({ value: String(row.label ?? '') }))
            .filter((item) => item.value),
          { value: 'else', label: 'workflows.branches.else' },
        ],
      };
    case 'ask':
      if (key === 'answer')
        return {
          type: 'text',
          choices: rows(config.options)
            .map((row) => ({ value: String(row.label ?? '') }))
            .filter((item) => item.value),
        };
      if (key !== 'answered') {
        const field = rows(config.fields).find((row) => row.key === key);
        return field ? fieldInfo(field) : TEXT;
      }
      return OUTPUTS.ask.answered;
    case 'agent':
    case 'extract': {
      const field = rows(config.fields).find((row) => row.key === key);
      if (field) return fieldInfo(field);
      if (key === 'text') return TEXT;
      return OUTPUTS.extract[key] ?? TEXT;
    }
    case 'random':
      return { type: config.mode === 'number' ? 'number' : 'text' };
    case 'code':
      return ANY;
    case 'transform': {
      const mode = String(config.mode ?? '');
      if (mode === 'default')
        return templateInfo(graph, step.id, config.input, depth + 1);
      if (mode === 'map') {
        const values = rows(config.rows).map((row) => row.to);
        if (config.fallback) values.push(config.fallback);
        else return TEXT;
        return values.every(literal)
          ? {
              type: 'text',
              choices: [...new Set(values.map(String))].map((value) => ({
                value,
              })),
            }
          : TEXT;
      }
      if (mode === 'find' && config.all === true) return { type: 'list' };
      return { type: CONVERTED[mode] ?? 'text' };
    }
    default:
      return OUTPUTS[step.type]?.[key] ?? TEXT;
  }
}

/** A field a model fills in, or a setting people fill in. */
export function fieldInfo(field: Row): ValueInfo {
  const type = String(field.type ?? 'text');
  if (type === 'choice') {
    const choices = fieldOptions(field.options).map((value) => ({ value }));
    return choices.length ? { type: 'text', choices } : TEXT;
  }
  return type === 'secret' ? TEXT : { type: (type as ValueType) || 'text' };
}

export const fieldOptions = (value: unknown) =>
  (Array.isArray(value)
    ? value.map(String)
    : String(value ?? '').split(/[,，]/)
  )
    .map((item) => item.trim())
    .filter(Boolean);

/** The texts a constant can be, when every step setting it uses a fixed one. */
function constants(graph: WorkflowGraph, name: string): ValueInfo {
  const values = graph.nodes.flatMap((step) =>
    step.type === 'set'
      ? rows(step.config.items)
          .filter((row) => row.key === name)
          .map((row) => row.value)
      : [],
  );
  const unique = [...new Set(values.map(String))];
  return values.every(literal) && unique.length > 1
    ? { type: 'text', choices: unique.map((value) => ({ value })) }
    : TEXT;
}

function merge(infos: ValueInfo[]): ValueInfo {
  const [first, ...rest] = infos;
  if (!first) return ANY;
  if (rest.some((info) => info.type !== first.type)) return ANY;
  return JSON.stringify(infos.map((info) => info.choices ?? null)) ===
    JSON.stringify(infos.map(() => first.choices ?? null))
    ? first
    : { type: first.type };
}

/** What a path read by a step is, e.g. `llm_1.text` or `memory.run.name`. */
export function pathInfo(
  graph: WorkflowGraph,
  stepId: string,
  path: string,
  depth = 0,
): ValueInfo {
  const [head, ...tail] = path.split('.');
  const rest = tail.join('.');
  const upstream = upstreamSteps(graph, stepId);
  if (head === 'memory') {
    const writers = (
      upstream.some((step) => outputKeys(step).includes(path))
        ? upstream
        : graph.nodes
    ).filter((step) => writesMemory(step) && outputKeys(step).includes(path));
    return merge(
      writers.map((step) => outputInfo(graph, step, path, depth + 1)),
    );
  }
  if (head === 'settings') {
    const setting = graph.settings?.find((item) => item.key === rest);
    return setting ? fieldInfo({ ...setting }) : ANY;
  }
  if (head === 'trigger') {
    const starts = upstream.filter((step) => step.type === 'start');
    return merge(
      (starts.length ? starts : startsOf(graph))
        .filter((step) => startOutputs(step).includes(rest))
        .map((step) => outputInfo(graph, step, rest, depth + 1)),
    );
  }
  const step = stepById(graph, head);
  if (!step || !rest) return ANY;
  return matchKey(step, rest) === rest
    ? outputInfo(graph, step, rest, depth + 1)
    : ANY;
}

/** What a template makes: a lone variable keeps its type, anything else is text. */
export function templateInfo(
  graph: WorkflowGraph,
  stepId: string,
  value: unknown,
  depth = 0,
): ValueInfo {
  const path = singleRef(value);
  return path ? pathInfo(graph, stepId, path, depth) : TEXT;
}

/** Type of a value seen in a run. */
export function runtimeType(value: unknown): ValueType {
  if (typeof value === 'boolean') return 'boolean';
  if (typeof value === 'number') return 'number';
  if (typeof value === 'string') return 'text';
  if (Array.isArray(value)) return 'list';
  return value && typeof value === 'object' ? 'object' : 'any';
}

const NUMBER_OPS = ['gt', 'gte', 'lt', 'lte'];
const TEXT_OPS = [
  'contains',
  'not_contains',
  'equals',
  'not_equals',
  'starts_with',
  'ends_with',
  'is_empty',
  'not_empty',
];

/** Comparisons that make sense for a value, the usual one first. */
export function conditionOps({ type, choices }: ValueInfo): string[] {
  if (choices) return ['equals', 'not_equals'];
  switch (type) {
    case 'boolean':
      return ['is_true', 'is_false'];
    case 'number':
      return ['equals', 'not_equals', ...NUMBER_OPS, 'is_empty', 'not_empty'];
    case 'list':
      return [
        'contains',
        'not_contains',
        'count_gte',
        'count_lte',
        'is_empty',
        'not_empty',
      ];
    case 'voice':
      return ['not_empty', 'is_empty'];
    case 'object':
      return ['not_empty', 'is_empty', 'contains', 'not_contains'];
    case 'any':
      return [...TEXT_OPS, ...NUMBER_OPS, 'is_true', 'is_false', 'regex'];
    default:
      return [...TEXT_OPS, ...NUMBER_OPS, 'regex'];
  }
}

const UNARY = new Set(['is_empty', 'not_empty', 'is_true', 'is_false']);
export const isUnary = (op: string) => UNARY.has(op);

/** Keep a comparison that still fits its value; otherwise start over. */
export function fitRule(info: ValueInfo, rule: Row): Row {
  const ops = conditionOps(info);
  if (!ops.includes(String(rule.op))) {
    const { right: _right, ...rest } = rule;
    return { ...rest, op: ops[0], right: '' };
  }
  const right = String(rule.right ?? '');
  return info.choices &&
    right &&
    !info.choices.some((choice) => choice.value === right)
    ? { ...rule, right: '' }
    : rule;
}

/** Fit one comparison of a condition after a variable was dropped on it. */
export function fitCondition(
  graph: WorkflowGraph,
  id: string,
  field: string,
): WorkflowGraph {
  const match = /^cases\.(\d+)\.rules\.(\d+)\.left$/.exec(field);
  if (!match) return graph;
  return {
    ...graph,
    nodes: graph.nodes.map((step) =>
      step.id !== id || step.type !== 'condition'
        ? step
        : {
            ...step,
            config: {
              ...step.config,
              cases: rows(step.config.cases).map((item, index) =>
                index !== Number(match[1])
                  ? item
                  : {
                      ...item,
                      rules: rows(item.rules).map((rule, at) =>
                        at !== Number(match[2])
                          ? rule
                          : fitRule(templateInfo(graph, id, rule.left), rule),
                      ),
                    },
              ),
            },
          },
    ),
  };
}
