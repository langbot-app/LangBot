import type { PipelineConfigTab } from '@/app/infra/entities/pipeline';
import { defaultPluginRunner } from '@/app/home/pipelines/pipeline-config-safety';

type Values = Record<string, unknown>;

/** First model the Workspace can really call; LangBot Models need an account. */
export function firstModel(
  models: { uuid: string; provider?: { requester?: string } }[],
  langbotRequester: string,
  signedIn: boolean,
): string | undefined {
  return models.find(
    (model) => signedIn || model.provider?.requester !== langbotRequester,
  )?.uuid;
}

/** A usable Agent to start from: the usual way to run, its defaults and a model. */
export function defaultAgent(
  schema: PipelineConfigTab | null,
  model?: string,
): Values {
  const options =
    schema?.stages
      .find((stage) => stage.name === 'runner')
      ?.config.find((item) => item.name === 'id')?.options ?? [];
  const id = defaultPluginRunner(options);
  const values: Values = {};
  for (const item of schema?.stages.find((stage) => stage.name === id)
    ?.config ?? []) {
    values[item.name] = structuredClone(item.default);
    if (!model) continue;
    if (item.type === 'model-fallback-selector')
      values[item.name] = { primary: model, fallbacks: [] };
    else if (item.type === 'llm-model-selector') values[item.name] = model;
  }
  return {
    runner: { id },
    runner_config: id ? { [id]: values } : {},
    // Tools are added on purpose, one by one.
    allowed_tools: [],
    allowed_platform_tools: [],
  };
}

/** Replace the instructions of an Agent, wherever its runner keeps them. */
export function withInstructions(
  agent: Values,
  schema: PipelineConfigTab | null,
  content: string,
): Values {
  const id = String((agent.runner as { id?: string })?.id ?? '');
  const field = schema?.stages
    .find((stage) => stage.name === id)
    ?.config.find((item) => item.type === 'prompt-editor');
  if (!field) return agent;
  const configs = agent.runner_config as Record<string, Values>;
  return {
    ...agent,
    runner_config: {
      ...configs,
      [id]: { ...configs[id], [field.name]: [{ role: 'system', content }] },
    },
  };
}
