import type {
  WorkflowEdge,
  WorkflowGraph,
  WorkflowPosition,
  WorkflowStep,
  WorkflowStepType,
  WorkflowTrigger,
} from '@/app/infra/entities/api';
import { STEP_META } from './catalog';

/** A step's outgoing connection point (`branch` for branching steps). */
export interface Slot {
  from: string;
  branch?: string;
}

const sameSlot = (edge: WorkflowEdge, slot: Slot) =>
  edge.from === slot.from && (edge.branch ?? undefined) === slot.branch;

const edgeFrom = (slot: Slot, to: string): WorkflowEdge => ({
  from: slot.from,
  to,
  ...(slot.branch ? { branch: slot.branch } : {}),
});

export function stepById(graph: WorkflowGraph, id: string) {
  return graph.nodes.find((node) => node.id === id);
}

export function childAt(graph: WorkflowGraph, slot: Slot): string | undefined {
  return graph.edges.find((edge) => sameSlot(edge, slot))?.to;
}

export function startsOf(graph: WorkflowGraph): WorkflowStep[] {
  return graph.nodes.filter((node) => node.type === 'start');
}

export const triggerOf = (step: WorkflowStep) =>
  step.config as unknown as WorkflowTrigger;

function walk(
  graph: WorkflowGraph,
  id: string,
  direction: 'up' | 'down',
): string[] {
  const seen: string[] = [];
  let queue = [id];
  while (queue.length) {
    const next: string[] = [];
    for (const edge of graph.edges) {
      const [near, far] =
        direction === 'up' ? [edge.to, edge.from] : [edge.from, edge.to];
      if (queue.includes(near) && far !== id && !seen.includes(far)) {
        seen.push(far);
        next.push(far);
      }
    }
    queue = next;
  }
  return seen;
}

/** Every step that may run before this one, starts first. */
export function upstreamSteps(
  graph: WorkflowGraph,
  id: string,
): WorkflowStep[] {
  const steps = walk(graph, id, 'up')
    .reverse()
    .map((item) => stepById(graph, item))
    .filter((step): step is WorkflowStep => Boolean(step));
  return [
    ...steps.filter((step) => step.type === 'start'),
    ...steps.filter((step) => step.type !== 'start'),
  ];
}

export function downstreamIds(graph: WorkflowGraph, id: string) {
  return walk(graph, id, 'down');
}

/** Starts whose flow includes this step (a start counts itself). */
export function upstreamStarts(
  graph: WorkflowGraph,
  id: string,
): WorkflowStep[] {
  const up = new Set([id, ...walk(graph, id, 'up')]);
  return startsOf(graph).filter((step) => up.has(step.id));
}

export function newStepId(graph: WorkflowGraph, type: WorkflowStepType) {
  const taken = new Set(graph.nodes.map((node) => node.id));
  if (type === 'start' && !taken.has('start')) return 'start';
  let index = type === 'start' ? 2 : 1;
  while (taken.has(`${type}_${index}`)) index += 1;
  return `${type}_${index}`;
}

export function canConnect(
  graph: WorkflowGraph,
  from: string,
  to: string,
): boolean {
  const source = stepById(graph, from);
  const target = stepById(graph, to);
  if (!source || !target || from === to) return false;
  if (target.type === 'start' || STEP_META[source.type]?.terminal) return false;
  return !downstreamIds(graph, to).includes(from);
}

/** Connect a slot to a step; a slot leads to one step, so it replaces the old one. */
export function connect(
  graph: WorkflowGraph,
  slot: Slot,
  to: string,
): WorkflowGraph {
  if (!canConnect(graph, slot.from, to)) return graph;
  return {
    ...graph,
    edges: [
      ...graph.edges.filter((edge) => !sameSlot(edge, slot)),
      edgeFrom(slot, to),
    ],
  };
}

export function disconnect(graph: WorkflowGraph, slot: Slot): WorkflowGraph {
  return {
    ...graph,
    edges: graph.edges.filter((edge) => !sameSlot(edge, slot)),
  };
}

const ROW = 180;

/** Add a step, optionally on a slot; the step already there moves behind it. */
export function addStep(
  graph: WorkflowGraph,
  type: WorkflowStepType,
  name: string,
  position: WorkflowPosition,
  slot?: Slot,
): { graph: WorkflowGraph; id: string } {
  const meta = STEP_META[type];
  const id = newStepId(graph, type);
  const step: WorkflowStep = {
    id,
    type,
    name,
    config: meta.defaults(),
    position,
  };
  let nodes = [...graph.nodes, step];
  let edges = graph.edges;
  const existing = slot && childAt(graph, slot);
  if (slot) {
    edges = [
      ...edges.filter((edge) => !sameSlot(edge, slot)),
      edgeFrom(slot, id),
    ];
  }
  if (existing && !meta.terminal) {
    edges = [
      ...edges,
      edgeFrom(
        { from: id, branch: meta.branching ? 'else' : undefined },
        existing,
      ),
    ];
    // Make room below for the steps that now follow the new one.
    const moved = new Set([existing, ...downstreamIds(graph, existing)]);
    nodes = nodes.map((node) =>
      moved.has(node.id) && node.position
        ? {
            ...node,
            position: { x: node.position.x, y: node.position.y + ROW },
          }
        : node,
    );
  }
  return { id, graph: { nodes, edges } };
}

export function addStarts(
  graph: WorkflowGraph,
  triggers: WorkflowTrigger[],
): { graph: WorkflowGraph; ids: string[] } {
  let next = graph;
  const ids: string[] = [];
  for (const trigger of triggers) {
    const id = newStepId(next, 'start');
    const right = Math.max(
      ...next.nodes.map((node) => node.position?.x ?? 0),
      -340,
    );
    const top = Math.min(
      ...startsOf(next).map((node) => node.position?.y ?? 0),
      0,
    );
    ids.push(id);
    next = {
      ...next,
      nodes: [
        ...next.nodes,
        {
          id,
          type: 'start',
          name: '',
          config: { ...trigger },
          position: { x: right + 340, y: top },
        },
      ],
    };
  }
  return { graph: next, ids };
}

/**
 * Remove steps. The steps around a removed plain step are joined up; the
 * branches of a removed branching step stay on the canvas, unconnected.
 */
export function removeSteps(
  graph: WorkflowGraph,
  ids: string[],
): WorkflowGraph {
  let next = graph;
  for (const id of ids) {
    const step = stepById(next, id);
    if (!step) continue;
    if (step.type === 'start' && startsOf(next).length === 1) continue;
    const outgoing = next.edges.filter((edge) => edge.from === id);
    const follow =
      step.type !== 'start' && !STEP_META[step.type]?.branching
        ? outgoing[0]?.to
        : undefined;
    next = {
      nodes: next.nodes.filter((node) => node.id !== id),
      edges: next.edges.flatMap((edge) => {
        if (edge.from === id) return [];
        if (edge.to !== id) return [edge];
        return follow ? [{ ...edge, to: follow }] : [];
      }),
    };
  }
  return next;
}

/** Drop the connections of branches that no longer exist on a step. */
export function pruneBranches(
  graph: WorkflowGraph,
  id: string,
  branchIds: string[],
): WorkflowGraph {
  return {
    ...graph,
    edges: graph.edges.filter(
      (edge) =>
        edge.from !== id || !edge.branch || branchIds.includes(edge.branch),
    ),
  };
}

export function updateStep(
  graph: WorkflowGraph,
  id: string,
  patch: Partial<Pick<WorkflowStep, 'name' | 'config' | 'position'>>,
): WorkflowGraph {
  return {
    ...graph,
    nodes: graph.nodes.map((node) =>
      node.id === id ? { ...node, ...patch } : node,
    ),
  };
}

/** Sent message parts follow the text, image and voice fields. */
export function withContent(
  step: WorkflowStep,
  config: Record<string, unknown>,
): Record<string, unknown> {
  if (step.type !== 'reply' && step.type !== 'send') return config;
  const { content: _content, ...rest } = config;
  if (!rest.image && !rest.voice) {
    // Parts authored through the API stay as they are.
    return rest.text || !_content ? rest : config;
  }
  return {
    ...rest,
    content: [
      ...(rest.text ? [{ type: 'text', text: rest.text }] : []),
      ...(rest.image ? [{ type: 'image', ref: rest.image }] : []),
      ...(rest.voice ? [{ type: 'voice', ref: rest.voice }] : []),
    ],
  };
}
