import type { WorkflowGraph, WorkflowStep } from '@/app/infra/entities/api';
import {
  STEP_META,
  rememberedKeys,
  stepOutputs,
  writesMemory,
} from './catalog';
import {
  stepById,
  triggerOf,
  upstreamSteps,
  withContent,
} from './flow';
import { eventFields } from './platform';
import { refToken, templateRefs } from './template';

/** Keys a start offers, the most useful ones first. */
export function startOutputs(step: WorkflowStep): string[] {
  const trigger = triggerOf(step);
  const base = STEP_META.start.outputs;
  switch (trigger.type) {
    case 'event':
      return [
        ...eventFields((trigger.events as string[]) ?? []).map(
          (field) => `event.${field}`,
        ),
        'event_type',
        ...base.filter((key) => !['images', 'voice'].includes(key)),
        'event',
      ];
    case 'command':
      return [
        ...((trigger.args as { name?: string }[]) ?? [])
          .filter((arg) => arg.name)
          .map((arg) => `args.${arg.name}`),
        ...base,
      ];
    case 'schedule':
      return ['chat_id', 'chat_type', 'group_id', 'platform'];
    case 'webhook':
      return ['payload', 'text', 'platform'];
    default:
      return base;
  }
}

/** Output keys of any step; remembered values are `memory.<scope>.<key>`. */
export function outputKeys(step: WorkflowStep): string[] {
  if (step.type === 'start') return startOutputs(step);
  if (writesMemory(step))
    return rememberedKeys(step).map((key) => `memory.${key}`);
  return stepOutputs(step);
}

export const outputPath = (step: WorkflowStep, key: string) =>
  writesMemory(step) ? key : `${step.id}.${key}`;

/** Keys every one of these starts offers. */
export function commonStartKeys(starts: WorkflowStep[]): string[] {
  const [first, ...rest] = starts;
  if (!first) return [];
  return startOutputs(first).filter((key) =>
    rest.every((step) => startOutputs(step).includes(key)),
  );
}

type Config = Record<string, unknown>;

export function readField(config: Config, path: string): unknown {
  return path
    .split('.')
    .reduce<unknown>(
      (value, key) =>
        value && typeof value === 'object'
          ? (value as Record<string, unknown>)[key]
          : undefined,
      config,
    );
}

function writeValue(target: unknown, keys: string[], value: unknown): unknown {
  if (!keys.length) return value;
  const [key, ...rest] = keys;
  if (Array.isArray(target)) {
    return target.map((item, index) =>
      String(index) === key ? writeValue(item, rest, value) : item,
    );
  }
  const record = (target ?? {}) as Config;
  return { ...record, [key]: writeValue(record[key], rest, value) };
}

/** Write a config field by path, keeping the sent message parts in step. */
export function writeField(
  step: WorkflowStep,
  path: string,
  value: unknown,
): Config {
  return withContent(
    step,
    writeValue(step.config, path.split('.'), value) as Config,
  );
}

const rows = (value: unknown): Config[] =>
  Array.isArray(value) ? (value as Config[]) : [];

/** Fields worth a port even before they use a variable. */
function primaryFields(step: WorkflowStep): string[] {
  const config = step.config;
  switch (step.type) {
    case 'llm':
      return ['prompt'];
    case 'agent':
    case 'classify':
    case 'extract':
      return ['input'];
    case 'tool':
    case 'operation':
      return Object.keys((config.params as Config) ?? {}).map(
        (key) => `params.${key}`,
      );
    case 'knowledge':
      return ['query'];
    case 'convert':
      return ['input'];
    case 'tts':
    case 'reply':
    case 'ask':
    case 'handoff':
    case 'call':
      return ['text'];
    case 'asr':
      return ['voice'];
    case 'send':
      return ['target_id', 'text'];
    case 'http':
      return config.method && config.method !== 'GET'
        ? ['url', 'body']
        : ['url'];
    case 'condition':
      return rows(config.cases).flatMap((item, index) =>
        rows(item.rules).map((_, rule) => `cases.${index}.rules.${rule}.left`),
      );
    case 'transform':
      return config.mode === 'date' ? [] : ['input'];
    case 'remember':
    case 'set':
      return rows(config.items).map((_, index) => `items.${index}.value`);
    case 'code':
      return Object.keys((config.inputs as Config) ?? {}).map(
        (key) => `inputs.${key}`,
      );
    case 'platform':
      return Object.entries((config.params as Config) ?? {}).flatMap(
        ([key, value]) => {
          if (key === 'action') return [];
          if (value && typeof value === 'object')
            return Object.keys(value).map((name) => `params.${key}.${name}`);
          return typeof value === 'string' ? [`params.${key}`] : [];
        },
      );
    default:
      return [];
  }
}

function stringFields(value: unknown, path = ''): [string, string][] {
  if (typeof value === 'string') return [[path, value]];
  if (!value || typeof value !== 'object') return [];
  return Object.entries(value).flatMap(([key, item]) =>
    stringFields(item, path ? `${path}.${key}` : key),
  );
}

const BLOCK = /\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}/g;
const PATH = /[\p{L}_][\p{L}\p{M}\p{N}_]*(?:\.[\p{L}\p{M}\p{N}_]+)+/gu;

/** Variable paths a template reads, including ones inside Jinja expressions. */
export function usedPaths(text: string): string[] {
  const paths = (text.match(BLOCK) ?? []).flatMap((block) =>
    (block.replace(/'[^']*'|"[^"]*"/g, '').match(PATH) ?? []).map(String),
  );
  return [...new Set(paths)];
}

/** Template fields of a step, as config paths. */
export function inputFields(step: WorkflowStep): string[] {
  if (step.type === 'start') return [];
  const used = stringFields(step.config)
    .filter(
      ([path, text]) =>
        !path.startsWith('content.') &&
        !(step.type === 'code' && path === 'code') &&
        usedPaths(text).length > 0,
    )
    .map(([path]) => path);
  return [...new Set([...primaryFields(step), ...used])];
}

/** The output key a path falls under, e.g. `json.items.0` under `json`. */
export function matchKey(step: WorkflowStep, rest: string): string {
  const key = outputKeys(step)
    .filter((item) => rest === item || rest.startsWith(`${item}.`))
    .sort((left, right) => right.length - left.length)[0];
  return key ?? rest.split('.')[0];
}

export interface DataLink {
  id: string;
  source: string;
  key: string;
  target: string;
  field: string;
  /** The path written in the template. */
  path: string;
  /** Written as a plain `{{ path }}`, so the line can be removed. */
  simple: boolean;
}

/** Where every variable on the canvas comes from. */
export function dataLinks(graph: WorkflowGraph): DataLink[] {
  const links: DataLink[] = [];
  const ids = new Set<string>();
  for (const target of graph.nodes) {
    if (target.type === 'start') continue;
    // Most fields only name a step directly, so look upstream only when asked.
    let upstream: WorkflowStep[] | undefined;
    const before = () => (upstream ??= upstreamSteps(graph, target.id));
    for (const field of inputFields(target)) {
      const text = readField(target.config, field);
      if (typeof text !== 'string') continue;
      const simple = new Set(templateRefs(text));
      for (const path of usedPaths(text)) {
        const [head, ...tail] = path.split('.');
        const rest = tail.join('.');
        const add = (source: WorkflowStep, key: string) => {
          const id = `data:${source.id}:${key}:${target.id}:${field}:${path}`;
          if (ids.has(id)) return;
          ids.add(id);
          links.push({
            id,
            source: source.id,
            key,
            target: target.id,
            field,
            path,
            simple: simple.has(path),
          });
        };
        if (head === 'trigger') {
          for (const step of before())
            if (step.type === 'start') {
              const key = matchKey(step, rest);
              if (startOutputs(step).includes(key)) add(step, key);
            }
        } else if (head === 'memory') {
          for (const step of before())
            for (const key of writesMemory(step) ? outputKeys(step) : [])
              if (path === key || path.startsWith(`${key}.`)) add(step, key);
        } else {
          const step = stepById(graph, head);
          if (step) add(step, matchKey(step, rest));
        }
      }
    }
  }
  return links;
}

const PREVIEW = 3;
/** Steps whose only output says they ran; shown once something uses it. */
const QUIET = new Set(['reply', 'send', 'handoff']);

/** Outputs shown on a card: the used ones plus the first few, or all of them. */
export function visibleOutputs(
  graph: WorkflowGraph,
  step: WorkflowStep,
  expanded: boolean,
  links = dataLinks(graph),
): { keys: string[]; hidden: number } {
  const all = outputKeys(step);
  const used = links
    .filter((link) => link.source === step.id)
    .map((link) => link.key);
  const keys = [
    ...all.filter(
      (key, index) =>
        used.includes(key) ||
        (!QUIET.has(step.type) && (expanded || index < PREVIEW)),
    ),
    ...used.filter(
      (key, index) => !all.includes(key) && used.indexOf(key) === index,
    ),
  ];
  if (QUIET.has(step.type)) return { keys, hidden: 0 };
  return {
    keys,
    hidden: all.length - all.filter((k) => keys.includes(k)).length,
  };
}

/** The reference to insert when an output is dragged onto a field. */
export function referenceFor(
  graph: WorkflowGraph,
  source: WorkflowStep,
  key: string,
  target: string,
): string | null {
  const upstream = upstreamSteps(graph, target);
  if (!upstream.some((step) => step.id === source.id)) return null;
  const starts = upstream.filter((step) => step.type === 'start');
  if (
    source.type === 'start' &&
    starts.length > 1 &&
    commonStartKeys(starts).includes(key)
  )
    return `trigger.${key}`;
  return outputPath(source, key);
}

/** Fields holding one value: a variable dropped there replaces it. */
const SINGLE = /^(voice|input|inputs\..+|cases\.\d+\.rules\.\d+\.left)$/;

const isSingle = (graph: WorkflowGraph, target: string, field: string) =>
  SINGLE.test(field) &&
  // What to ask an Agent is a text like any other.
  graph.nodes.find((node) => node.id === target)?.type !== 'agent';

export function addReference(
  graph: WorkflowGraph,
  target: string,
  field: string,
  path: string,
): WorkflowGraph {
  return mapField(graph, target, field, (text) =>
    templateRefs(text).includes(path)
      ? text
      : text && !isSingle(graph, target, field)
        ? `${text.trimEnd()} ${refToken(path)}`
        : refToken(path),
  );
}

export function removeReference(
  graph: WorkflowGraph,
  target: string,
  field: string,
  path: string,
): WorkflowGraph {
  const escaped = path.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return mapField(graph, target, field, (text) =>
    text
      .replace(new RegExp(`\\s?\\{\\{\\s*${escaped}\\s*\\}\\}`, 'g'), '')
      .replace(/^\s+/, ''),
  );
}

function mapField(
  graph: WorkflowGraph,
  target: string,
  field: string,
  change: (text: string) => string,
): WorkflowGraph {
  return {
    ...graph,
    nodes: graph.nodes.map((node) => {
      if (node.id !== target) return node;
      const value = readField(node.config, field);
      return {
        ...node,
        config: writeField(
          node,
          field,
          change(typeof value === 'string' ? value : ''),
        ),
      };
    }),
  };
}

/** Line colours, one per start. */
export const START_COLORS = [
  '#2288ee',
  '#10b981',
  '#f59e0b',
  '#8b5cf6',
  '#ec4899',
  '#14b8a6',
  '#ef4444',
  '#6366f1',
];

// A graph is replaced, not mutated, during normal editing. Cache the colour
// assigned to each start by its position so rendering every card does not scan
// the complete start list repeatedly. The length check also handles callers
// that append a start to an existing node array.
const startColorIndexes = new WeakMap<
  WorkflowStep[],
  { nodeCount: number; colors: Map<string, string> }
>();

export function startColor(graph: WorkflowGraph, id: string): string {
  let cached = startColorIndexes.get(graph.nodes);
  if (!cached || cached.nodeCount !== graph.nodes.length) {
    const colors = new Map<string, string>();
    let index = 0;
    for (const step of graph.nodes) {
      if (step.type !== 'start') continue;
      colors.set(step.id, START_COLORS[index % START_COLORS.length]);
      index += 1;
    }
    cached = { nodeCount: graph.nodes.length, colors };
    startColorIndexes.set(graph.nodes, cached);
  }
  return cached.colors.get(id) ?? START_COLORS[0];
}
