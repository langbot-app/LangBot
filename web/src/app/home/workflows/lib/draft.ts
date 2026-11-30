import type {
  WorkflowGraph,
  WorkflowPosition,
  WorkflowStep,
} from '@/app/infra/entities/api';
import { STEP_META, stepBranches } from './catalog';
import { layout, withPositions } from './layout';

export interface DraftEdge {
  from: string;
  to: string;
  branch?: string;
}

/** Changes to a workflow that are not saved, maybe not even complete. */
export interface WorkflowDraft {
  nodes: WorkflowStep[];
  remove: string[];
  /** All connections of the result; the existing ones when not given. */
  edges?: DraftEdge[];
  writing: WorkflowStep | null;
  done: boolean;
}

export interface DraftPreview {
  graph: WorkflowGraph;
  writing: string | null;
  changed: Set<string>;
  done: boolean;
  /** Changes a workflow that has steps already. */
  update: boolean;
}

const LISTS = [
  'cases',
  'categories',
  'options',
  'items',
  'fields',
  'rows',
  'content',
] as const;

const isObject = (value: unknown): value is Record<string, unknown> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value);

/** Nobody checked a draft yet: keep only what cards can show. */
function showable(step: WorkflowStep): WorkflowStep {
  const config: Record<string, unknown> = isObject(step.config)
    ? { ...step.config }
    : {};
  for (const key of LISTS) {
    if (config[key] === undefined) continue;
    if (!Array.isArray(config[key])) delete config[key];
    else config[key] = (config[key] as unknown[]).filter(isObject);
  }
  if (Array.isArray(config.cases))
    config.cases = config.cases.map((row) => ({
      ...row,
      rules: Array.isArray(row.rules) ? row.rules.filter(isObject) : [],
    }));
  if (step.type === 'start' && !config.type) config.type = 'message';
  if (step.type === 'start' && config.type === 'event')
    config.events = Array.isArray(config.events)
      ? config.events.filter((event) => typeof event === 'string')
      : [];
  // Drafts describe an Agent in short form; saving turns it into a full one.
  if (step.type === 'agent' && !isObject(config.agent))
    config.agent = {
      runner: { id: 'plugin:langbot-team/LocalAgent/default' },
      runner_config: {},
      allowed_tools: [],
    };
  return { ...step, name: step.name ?? '', config };
}

/** Until the connections are known, steps follow in the order they were written. */
function chain(steps: WorkflowStep[]): DraftEdge[] {
  const edges: DraftEdge[] = [];
  let previous: WorkflowStep | null = null;
  for (const step of steps) {
    if (previous && step.type !== 'start') {
      const branches: { id: string }[] | null = stepBranches(
        previous,
        '',
        () => '',
      );
      edges.push({
        from: previous.id,
        to: step.id,
        ...(branches ? { branch: branches[0].id } : {}),
      });
    }
    previous = STEP_META[step.type]?.terminal ? null : step;
  }
  return edges;
}

/** Keeps steps whose content is the same, so their cards do not render again. */
const cache = new WeakMap<WorkflowStep, WorkflowStep>();
function shown(step: WorkflowStep) {
  let result = cache.get(step);
  if (!result) cache.set(step, (result = showable(step)));
  return result;
}

/** How a workflow looks with a draft applied. */
export function previewDraft(
  base: WorkflowGraph,
  draft: WorkflowDraft,
): DraftPreview {
  const before = new Map(base.nodes.map((step) => [step.id, step]));
  const drafted = new Map(draft.nodes.map((step) => [step.id, shown(step)]));
  if (draft.writing && STEP_META[draft.writing.type]) {
    const known = drafted.get(draft.writing.id) ?? before.get(draft.writing.id);
    const writing = showable(draft.writing);
    // A step being rewritten keeps its parts until the new ones are there.
    drafted.set(
      writing.id,
      known?.type === writing.type
        ? { ...writing, config: { ...known.config, ...writing.config } }
        : writing,
    );
  }
  const removed = new Set(draft.remove.filter((id) => !drafted.has(id)));
  // The start every new workflow has gives way to the ones it is built with.
  const only =
    base.nodes.length === 1 && !base.edges.length ? base.nodes[0].id : null;
  if (
    only &&
    !drafted.has(only) &&
    [...drafted.values()].some((step) => step.type === 'start') &&
    !draft.edges?.some((edge) => edge?.from === only)
  )
    removed.add(only);
  const place = (step: WorkflowStep): WorkflowStep => {
    const position = before.get(step.id)?.position;
    return position ? { ...step, position } : step;
  };
  const steps = [
    ...base.nodes
      .filter((step) => !removed.has(step.id))
      .map((step) => {
        const next = drafted.get(step.id);
        return next ? place(next) : step;
      }),
    ...[...drafted.values()].filter((step) => !before.has(step.id)),
  ].filter((step) => STEP_META[step.type]);
  const ids = new Set(steps.map((step) => step.id));
  const added = steps.filter((step) => !before.has(step.id));
  const known = draft.edges?.filter(
    (edge) =>
      isObject(edge) &&
      typeof edge.from === 'string' &&
      typeof edge.to === 'string',
  );
  // An empty workflow being filled: its only step is the start.
  const empty = base.nodes.length <= 1 && !base.edges.length;
  const all: DraftEdge[] =
    known ?? (empty ? chain(steps) : [...base.edges, ...chain(added)]);
  const edges = all.filter((edge) => ids.has(edge.from) && ids.has(edge.to));
  const draftGraph = { ...base, nodes: steps, edges } as WorkflowGraph;

  let graph: WorkflowGraph;
  if (empty) {
    // Connections come first, so steps not written yet keep their place free.
    const missing = new Set(
      (known ?? []).flatMap((edge) => [edge.from, edge.to]),
    );
    steps.forEach((step) => missing.delete(step.id));
    const ghosts = [...missing].map((id) => ({
      id,
      type: 'set' as const,
      name: '',
      config: {},
    }));
    const places = new Map<string, WorkflowPosition | undefined>(
      layout({
        ...draftGraph,
        nodes: [...steps, ...ghosts],
        edges: all,
      } as WorkflowGraph).nodes.map((step) => [step.id, step.position]),
    );
    graph = {
      ...draftGraph,
      nodes: steps.map((step) => ({ ...step, position: places.get(step.id) })),
    };
  } else graph = withPositions(draftGraph);

  return {
    graph,
    writing:
      draft.writing && ids.has(draft.writing.id) ? draft.writing.id : null,
    changed: new Set(
      steps
        .filter((step) => {
          const old = before.get(step.id);
          return (
            drafted.has(step.id) &&
            (!old ||
              old.name !== step.name ||
              JSON.stringify(old.config) !== JSON.stringify(step.config))
          );
        })
        .map((step) => step.id),
    ),
    done: draft.done,
    update: !empty,
  };
}
