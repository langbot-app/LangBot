import type { WorkflowGraph, WorkflowStep } from '@/app/infra/entities/api';
import type { PipelineConfigTab } from '@/app/infra/entities/pipeline';
import { defaultAgent } from './agent';

type Values = Record<string, unknown>;

/** Steps that read a model of this kind. */
const MODEL_STEPS: Record<string, 'llm' | 'tts' | 'asr'> = {
  llm: 'llm',
  classify: 'llm',
  extract: 'llm',
  tts: 'tts',
  asr: 'asr',
};

/** Fields a template leaves empty because only a Workspace can fill them. */
const BINDINGS: Record<string, string[]> = {
  knowledge: ['kb_uuid'],
  send: ['bot_uuid', 'target_id'],
  platform: ['bot_uuid'],
  call: ['target_uuid'],
  handoff: ['target_uuid'],
  tool: ['tool'],
  table: ['table'],
};

/** Accounts, chats and resources an action had before it was shared. */
function hasEmptyId(params: unknown): boolean {
  if (Array.isArray(params)) return params.some(hasEmptyId);
  if (!params || typeof params !== 'object') return false;
  return Object.entries(params).some(
    ([key, value]) =>
      (/(^|_)(ids?|uuids?)$|Ids?$/.test(key) &&
        (value === '' || (Array.isArray(value) && value.length === 0))) ||
      hasEmptyId(value),
  );
}

export interface TemplateModels {
  llm?: string;
  tts?: string;
  asr?: string;
}

function systemPrompt(agent: Values): string {
  const id = String((agent.runner as { id?: string })?.id ?? '');
  const configs = (agent.runner_config ?? {}) as Record<string, Values>;
  for (const value of Object.values(configs[id] ?? {})) {
    if (
      Array.isArray(value) &&
      value[0] &&
      typeof value[0] === 'object' &&
      (value[0] as { role?: string }).role === 'system'
    ) {
      return String((value[0] as { content?: string }).content ?? '');
    }
  }
  return '';
}

/** An Agent from a template, made to run here: a known runner and a model. */
export function bindAgent(
  agent: Values,
  runners: PipelineConfigTab | null,
  model?: string,
): Values {
  const id = String((agent.runner as { id?: string })?.id ?? '');
  // An imported template is not approval to send data to a local machine.
  const stage = id.startsWith('runtime:')
    ? undefined
    : runners?.stages.find((item) => item.name === id);
  if (!stage) {
    // The runner is not installed here: start from the usual one, keep the instructions.
    const fresh = defaultAgent(runners, model);
    const freshId = String((fresh.runner as { id?: string }).id ?? '');
    const field = runners?.stages
      .find((item) => item.name === freshId)
      ?.config.find((item) => item.type === 'prompt-editor');
    const prompt = systemPrompt(agent);
    if (!field || !prompt) return fresh;
    const configs = fresh.runner_config as Record<string, Values>;
    return {
      ...fresh,
      runner_config: {
        ...configs,
        [freshId]: {
          ...configs[freshId],
          [field.name]: [{ role: 'system', content: prompt }],
        },
      },
    };
  }
  const configs = (agent.runner_config ?? {}) as Record<string, Values>;
  const values: Values = { ...(configs[id] ?? {}) };
  for (const item of stage.config) {
    const value = values[item.name];
    if (value === undefined) values[item.name] = structuredClone(item.default);
    if (!model) continue;
    if (item.type === 'model-fallback-selector') {
      const primary = (value as { primary?: string } | undefined)?.primary;
      if (!primary) values[item.name] = { primary: model, fallbacks: [] };
    } else if (item.type === 'llm-model-selector' && !value) {
      values[item.name] = model;
    }
  }
  return { ...agent, runner_config: { ...configs, [id]: values } };
}

/**
 * A template-market workflow made ready for this Workspace: empty model
 * fields get the first usable model, Agents a runner that exists here.
 * `unfilled` lists the steps that still need something picked by hand.
 */
export function bindTemplate(
  graph: WorkflowGraph,
  models: TemplateModels,
  runners: PipelineConfigTab | null,
): { graph: WorkflowGraph; unfilled: string[] } {
  const unfilled: string[] = [];
  const nodes = graph.nodes.map((node): WorkflowStep => {
    const config = { ...(node.config as Values) };
    // A template cannot authorize delegation or select a Workspace's files.
    if (node.type === 'dispatch_agent') {
      Object.assign(config, {
        target_uuid: '',
        bot_uuid: '',
        allowed_chats: '',
        allowed_senders: '',
        input_files: '',
      });
      unfilled.push(node.id);
    }
    if (node.type === 'agent_receipt' && config.reply_files) {
      config.reply_files = '';
      unfilled.push(node.id);
    }
    const kind = MODEL_STEPS[node.type];
    if (kind && !config.model_uuid) {
      if (models[kind]) config.model_uuid = models[kind];
      else unfilled.push(node.id);
    }
    if (
      node.type === 'agent' &&
      config.agent &&
      typeof config.agent === 'object'
    ) {
      config.agent = bindAgent(config.agent as Values, runners, models.llm);
    }
    if ((BINDINGS[node.type] ?? []).some((field) => !config[field])) {
      unfilled.push(node.id);
    }
    if (
      ['platform', 'operation', 'tool'].includes(node.type) &&
      hasEmptyId(config.params)
    ) {
      unfilled.push(node.id);
    }
    // A command its author limited to some bots: choose which ones here.
    if (
      node.type === 'start' &&
      config.type === 'command' &&
      Array.isArray(config.bots) &&
      config.bots.length === 0
    ) {
      unfilled.push(node.id);
    }
    // Schedules and webhooks speak through a bot of this Workspace.
    if (
      node.type === 'start' &&
      (config.type === 'schedule' || config.type === 'webhook') &&
      !config.bot_uuid
    ) {
      unfilled.push(node.id);
    }
    return { ...node, config } as WorkflowStep;
  });
  // A marketplace author cannot opt the importing Workspace into shared execution.
  const { share_sandbox: _removed, ...template } = graph;
  return {
    graph: { ...template, nodes, settings: graph.settings ?? [] },
    unfilled: Array.from(new Set(unfilled)),
  };
}

/** The label of a market item in the reader's language. */
export function pickLocale(
  value: Record<string, string> | undefined,
  language: string,
): string {
  if (!value) return '';
  const lang = language.replace('-', '_');
  return (
    value[lang] ||
    Object.entries(value).find(
      ([key]) => key.split('_')[0] === lang.split('_')[0],
    )?.[1] ||
    value.en_US ||
    Object.values(value)[0] ||
    ''
  );
}
