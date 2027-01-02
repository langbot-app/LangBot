import type { WorkflowGraph, WorkflowStep } from '@/app/infra/entities/api';

export type ModelKind = 'llm' | 'tts' | 'asr';
export type ModelSelection = Partial<Record<ModelKind, string>>;
export type ModelScope = 'all' | 'empty';

const KINDS: Record<string, ModelKind> = {
  llm: 'llm',
  classify: 'llm',
  extract: 'llm',
  tts: 'tts',
  asr: 'asr',
};

export function modelKind(step: WorkflowStep): ModelKind | undefined {
  return KINDS[step.type];
}

export function batchModelTargets(
  graph: WorkflowGraph,
  models: ModelSelection,
  scope: ModelScope,
): WorkflowStep[] {
  return graph.nodes.filter((step) => {
    const kind = modelKind(step);
    if (!kind || !models[kind]) return false;
    const current = step.config.model_uuid;
    if (scope === 'empty' && current) return false;
    return current !== models[kind];
  });
}

export function applyBatchModels(
  graph: WorkflowGraph,
  models: ModelSelection,
  scope: ModelScope,
): WorkflowGraph {
  const targets = new Set(
    batchModelTargets(graph, models, scope).map((s) => s.id),
  );
  if (!targets.size) return graph;
  return {
    ...graph,
    nodes: graph.nodes.map((step) => {
      if (!targets.has(step.id)) return step;
      const config: Record<string, unknown> = {
        ...step.config,
        model_uuid: models[modelKind(step)!],
      };
      // Match the single-card LLM selector when switching providers.
      if (modelKind(step) === 'llm') delete config.reasoning;
      return { ...step, config };
    }),
  };
}
