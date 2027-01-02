import type { LucideIcon } from 'lucide-react';
import {
  AudioLines,
  ClipboardCheck,
  SendHorizontal,
  Bot,
  BookOpen,
  Code,
  Database,
  Dices,
  Forward,
  GitBranch,
  Globe,
  ImageIcon,
  History,
  MessageCircle,
  MessageCircleQuestion,
  Mic,
  Repeat,
  Reply,
  ScanText,
  Send,
  Shield,
  Settings2,
  Sparkles,
  Split,
  Table2,
  Timer,
  Type,
  Waypoints,
  Wand,
  Wrench,
} from 'lucide-react';
import type { WorkflowStep, WorkflowStepType } from '@/app/infra/entities/api';

export type StepCategory = 'ai' | 'logic' | 'action';

export interface StepMeta {
  type: WorkflowStepType;
  category: StepCategory;
  icon: LucideIcon;
  /** Tailwind classes for the icon tile. */
  tone: string;
  /** Static output keys; dynamic keys come from `outputs()`. */
  outputs: string[];
  /** Where the branches come from; a loop has the fixed `each` and `else`. */
  branching?: 'categories' | 'cases' | 'options' | 'loop';
  terminal?: boolean;
  defaults: () => Record<string, unknown>;
}

const AI = 'bg-blue-50 text-blue-600 dark:bg-blue-400/15 dark:text-blue-300';
const LOGIC =
  'bg-violet-50 text-violet-600 dark:bg-violet-400/15 dark:text-violet-300';
const DATA = 'bg-zinc-100 text-zinc-600 dark:bg-zinc-400/15 dark:text-zinc-200';
const ACTION =
  'bg-emerald-50 text-emerald-600 dark:bg-emerald-400/15 dark:text-emerald-300';
const NET = 'bg-sky-50 text-sky-600 dark:bg-sky-400/15 dark:text-sky-300';
const HANDOFF =
  'bg-amber-50 text-amber-600 dark:bg-amber-400/15 dark:text-amber-300';

export const STEP_META: Record<WorkflowStepType, StepMeta> = {
  start: {
    type: 'start',
    category: 'logic',
    icon: MessageCircle,
    tone: DATA,
    outputs: [
      'text',
      'sender_name',
      'sender_id',
      'is_group',
      'group_id',
      'chat_type',
      'chat_id',
      'message_id',
      'platform',
      'images',
      'voice',
    ],
    defaults: () => ({ type: 'message' }),
  },
  agent: {
    type: 'agent',
    category: 'ai',
    icon: Bot,
    tone: AI,
    outputs: ['text'],
    defaults: () => ({
      input: '{{ trigger.text }}',
      deliver: 'collect',
      use_history: true,
      agent: { runner: { id: '' }, runner_config: {}, allowed_tools: [] },
      fields: [],
    }),
  },
  call: {
    type: 'call',
    category: 'ai',
    icon: Waypoints,
    tone: HANDOFF,
    outputs: ['text'],
    defaults: () => ({
      target_type: 'chat',
      target_uuid: '',
      text: '',
      deliver: 'reply',
    }),
  },
  dispatch_agent: {
    type: 'dispatch_agent',
    category: 'ai',
    icon: SendHorizontal,
    tone: AI,
    outputs: ['request_id', 'run_id', 'status'],
    defaults: () => ({
      target_uuid: '',
      bot_uuid: '',
      allowed_chats: '',
      allowed_senders: '',
      text: '{{ trigger.text }}',
      input_files: '',
      ttl_seconds: 300,
    }),
  },
  agent_receipt: {
    type: 'agent_receipt',
    category: 'ai',
    icon: ClipboardCheck,
    tone: AI,
    outputs: [
      'request_id',
      'run_id',
      'status',
      'output_artifact_ids',
      'delivery',
      'message_id',
    ],
    defaults: () => ({ dispatch_id: '', action: 'wait', reply_files: '' }),
  },
  tool: {
    type: 'tool',
    category: 'action',
    icon: Wrench,
    tone: NET,
    outputs: ['text', 'result'],
    defaults: () => ({ tool: '', params: {} }),
  },
  operation: {
    type: 'operation',
    category: 'action',
    icon: Settings2,
    tone: NET,
    outputs: ['text', 'result'],
    defaults: () => ({ operation: '', params: {} }),
  },
  llm: {
    type: 'llm',
    category: 'ai',
    icon: Sparkles,
    tone: AI,
    outputs: ['text'],
    defaults: () => ({
      model_uuid: '',
      prompt: '{{ trigger.text }}',
      use_history: true,
      remove_think: true,
      on_error: 'stop',
    }),
  },
  classify: {
    type: 'classify',
    category: 'ai',
    icon: Split,
    tone: LOGIC,
    outputs: ['category'],
    branching: 'categories',
    defaults: () => ({
      model_uuid: '',
      input: '{{ trigger.text }}',
      categories: [{ id: 'c1', label: '', description: '' }],
    }),
  },
  extract: {
    type: 'extract',
    category: 'ai',
    icon: ScanText,
    tone: AI,
    outputs: ['ok'],
    defaults: () => ({
      model_uuid: '',
      input: '{{ trigger.text }}',
      fields: [{ key: '', description: '', type: 'text' }],
    }),
  },
  knowledge: {
    type: 'knowledge',
    category: 'ai',
    icon: BookOpen,
    tone: AI,
    outputs: ['text', 'chunks'],
    defaults: () => ({ kb_uuid: '', query: '{{ trigger.text }}', top_k: 5 }),
  },
  tts: {
    type: 'tts',
    category: 'ai',
    icon: AudioLines,
    tone: AI,
    outputs: ['voice'],
    defaults: () => ({ model_uuid: '', text: '' }),
  },
  asr: {
    type: 'asr',
    category: 'ai',
    icon: Mic,
    tone: AI,
    outputs: ['text'],
    defaults: () => ({ model_uuid: '', voice: '{{ trigger.voice }}' }),
  },
  condition: {
    type: 'condition',
    category: 'logic',
    icon: GitBranch,
    tone: LOGIC,
    outputs: ['matched'],
    branching: 'cases',
    defaults: () => ({
      cases: [
        {
          id: 'case1',
          label: '',
          match: 'all',
          rules: [{ left: '{{ trigger.text }}', op: 'contains', right: '' }],
        },
      ],
    }),
  },
  random: {
    type: 'random',
    category: 'logic',
    icon: Dices,
    tone: LOGIC,
    outputs: ['value'],
    defaults: () => ({ mode: 'pick', items: [''] }),
  },
  remember: {
    type: 'remember',
    category: 'logic',
    icon: Database,
    tone: DATA,
    outputs: [],
    defaults: () => ({
      scope: 'user',
      items: [{ key: '', op: 'set', value: '' }],
    }),
  },
  set: {
    type: 'set',
    category: 'logic',
    icon: Type,
    tone: DATA,
    outputs: [],
    defaults: () => ({ items: [{ key: '', type: 'text', value: '' }] }),
  },
  transform: {
    type: 'transform',
    category: 'logic',
    icon: Wand,
    tone: DATA,
    outputs: ['value'],
    defaults: () => ({
      mode: 'map',
      input: '',
      rows: [{ from: '', to: '' }],
      fallback: '',
    }),
  },
  history: {
    type: 'history',
    category: 'logic',
    icon: History,
    tone: DATA,
    outputs: ['text', 'messages', 'count'],
    defaults: () => ({ scope: 'conversation', limit: 50 }),
  },
  code: {
    type: 'code',
    category: 'logic',
    icon: Code,
    tone: DATA,
    outputs: [],
    defaults: () => ({ language: 'python', code: '', inputs: {}, outputs: [] }),
  },
  reply: {
    type: 'reply',
    category: 'action',
    icon: Reply,
    tone: ACTION,
    outputs: ['sent'],
    defaults: () => ({ text: '' }),
  },
  ask: {
    type: 'ask',
    category: 'action',
    icon: MessageCircleQuestion,
    tone: ACTION,
    outputs: ['answer', 'answered'],
    branching: 'options',
    defaults: () => ({
      text: '',
      mode: 'choice',
      options: [
        { id: 'o1', label: '' },
        { id: 'o2', label: '' },
      ],
      timeout: 10,
      responders: 'actor',
    }),
  },
  send: {
    type: 'send',
    category: 'action',
    icon: Send,
    tone: ACTION,
    outputs: ['sent'],
    defaults: () => ({ target_type: 'group', target_id: '', text: '' }),
  },
  http: {
    type: 'http',
    category: 'action',
    icon: Globe,
    tone: NET,
    outputs: ['status', 'body', 'json'],
    defaults: () => ({
      method: 'GET',
      url: '',
      headers: [],
      body: '',
      timeout: 15,
      on_error: 'stop',
    }),
  },
  platform: {
    type: 'platform',
    category: 'action',
    icon: Shield,
    tone: NET,
    outputs: ['result'],
    defaults: () => ({ action: '', params: {} }),
  },
  loop: {
    type: 'loop',
    category: 'logic',
    icon: Repeat,
    tone: LOGIC,
    outputs: ['item', 'index', 'count', 'results'],
    branching: 'loop',
    defaults: () => ({ items: '', limit: 100 }),
  },
  delay: {
    type: 'delay',
    category: 'logic',
    icon: Timer,
    tone: LOGIC,
    outputs: ['waited'],
    defaults: () => ({ amount: 5, unit: 'minutes' }),
  },
  table: {
    type: 'table',
    category: 'logic',
    icon: Table2,
    tone: DATA,
    outputs: ['rows', 'row', 'count', 'id'],
    defaults: () => ({ table: '', action: 'find', filters: [], values: {} }),
  },
  convert: {
    type: 'convert',
    category: 'action',
    icon: ImageIcon,
    tone: NET,
    outputs: ['image', 'images', 'text'],
    defaults: () => ({
      mode: 'text_image',
      input: '{{ trigger.text }}',
      template: '',
    }),
  },
  handoff: {
    type: 'handoff',
    category: 'action',
    icon: Forward,
    tone: HANDOFF,
    outputs: [],
    terminal: true,
    defaults: () => ({ target_type: 'chat', target_uuid: '', text: '' }),
  },
};

/** Steps the editor has a form for; others stay out of the picker. */
export const EDITABLE_TYPES = new Set<WorkflowStepType>([
  'agent',
  'call',
  'dispatch_agent',
  'agent_receipt',
  'tool',
  'operation',
  'llm',
  'classify',
  'extract',
  'condition',
  'set',
  'transform',
  'remember',
  'reply',
  'ask',
  'send',
  'http',
  'handoff',
  'knowledge',
  'random',
  'history',
  'code',
  'tts',
  'asr',
  'convert',
  'platform',
  'loop',
  'delay',
  'table',
]);

/** Order of steps in the picker; types the server does not offer are hidden. */
export const PICKER_ORDER: WorkflowStepType[] = [
  'agent',
  'call',
  'dispatch_agent',
  'agent_receipt',
  'llm',
  'classify',
  'extract',
  'knowledge',
  'tts',
  'asr',
  'convert',
  'condition',
  'loop',
  'delay',
  'set',
  'transform',
  'table',
  'random',
  'remember',
  'history',
  'code',
  'reply',
  'ask',
  'send',
  'tool',
  'http',
  'platform',
  'operation',
];

type Row = Record<string, unknown>;

function rows(value: unknown): Row[] {
  return Array.isArray(value)
    ? value.filter((row): row is Row => !!row && typeof row === 'object')
    : [];
}

const USER = ['id', 'nickname'];
const MEMBER = ['user.id', 'user.nickname', 'display_name', 'role'];
/** What the lookups return, by the end of their action name. */
const RESULTS: Record<string, string[]> = {
  event_get_actor: USER,
  platform_get_user_info: USER,
  event_get_group: ['id', 'name', 'member_count'],
  platform_get_group_info: ['id', 'name', 'member_count'],
  event_get_group_member: MEMBER,
  platform_get_group_member_info: MEMBER,
};

const platformResults = (step: WorkflowStep) =>
  (RESULTS[String(step.config.action)] ?? []).map((key) => `result.${key}`);

/** Output keys a later step can reference. */
export function stepOutputs(step: WorkflowStep): string[] {
  const keys = ownOutputs(step);
  // Later steps can tell what went wrong.
  return step.config.on_error === 'continue' && !keys.includes('error')
    ? [...keys, 'error']
    : keys;
}

function ownOutputs(step: WorkflowStep): string[] {
  const meta = STEP_META[step.type];
  if (!meta) return [];
  if (step.type === 'agent' && rows(step.config.fields).length) {
    return [
      ...rows(step.config.fields)
        .map((row) => String(row.key ?? ''))
        .filter(Boolean),
      'ok',
      'text',
    ];
  }
  if (step.type === 'ask' && step.config.mode === 'form') {
    return [
      ...rows(step.config.fields)
        .map((row) => String(row.key ?? ''))
        .filter(Boolean),
      'answered',
    ];
  }
  if (step.type === 'platform') {
    return [...meta.outputs, ...platformResults(step)];
  }
  if (step.type === 'table') {
    // Columns of a found row can be read as row.<column>.
    const columns = Array.isArray(step.config.columns)
      ? (step.config.columns as unknown[]).filter(
          (key): key is string => typeof key === 'string' && key !== '',
        )
      : [];
    return [...meta.outputs, ...columns.map((key) => `row.${key}`)];
  }
  if (step.type === 'extract') {
    return [
      ...rows(step.config.fields)
        .map((row) => String(row.key ?? ''))
        .filter(Boolean),
      'ok',
    ];
  }
  if (step.type === 'code') {
    return Array.isArray(step.config.outputs)
      ? step.config.outputs.filter(
          (key): key is string => typeof key === 'string' && key !== '',
        )
      : [];
  }
  return meta.outputs;
}

/** Steps whose outputs are read as `memory.<scope>.<key>`. */
export const writesMemory = (step: WorkflowStep) =>
  step.type === 'remember' || step.type === 'set';

/** Memory keys written by a step, as `scope.key` paths. */
export function rememberedKeys(step: WorkflowStep): string[] {
  if (!writesMemory(step)) return [];
  const scope =
    step.type === 'set' ? 'run' : String(step.config.scope ?? 'run');
  return rows(step.config.items)
    .map((row) => String(row.key ?? '').split('.')[0])
    .filter(Boolean)
    .map((key) => `${scope}.${key}`);
}

export interface BranchInfo {
  id: string;
  label: string;
  isElse?: boolean;
}

/** Branches of a branching step, always ending with the implicit `else`. */
export function stepBranches(
  step: WorkflowStep,
  elseLabel: string,
  fallback: (index: number) => string,
  loop: { each: string; done: string } = { each: 'each', done: elseLabel },
): BranchInfo[] | null {
  const meta = STEP_META[step.type];
  if (!meta?.branching) return null;
  if (meta.branching === 'loop')
    return [
      { id: 'each', label: loop.each },
      { id: 'else', label: loop.done, isElse: true },
    ];
  const list = rows(step.config[meta.branching]).map((row, index) => ({
    id: String(row.id ?? ''),
    label: String(row.label ?? '').trim() || fallback(index),
  }));
  return [...list, { id: 'else', label: elseLabel, isElse: true }];
}
