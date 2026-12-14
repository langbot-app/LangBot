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

interface NodeIndex {
  count: number;
  byId: Map<string, WorkflowStep>;
  starts: WorkflowStep[];
}

interface EdgeIndex {
  count: number;
  /** Positions in `graph.edges`, by the step each edge leaves or enters. */
  out: Map<string, number[]>;
  in: Map<string, number[]>;
  walks: Map<string, Walk>;
}

interface Walk {
  order: string[];
  seen: Set<string>;
}

// Graphs are replaced, not changed, on every edit, so each array is indexed
// once. The length check keeps an array that was changed in place correct.
const nodeIndexes = new WeakMap<WorkflowStep[], NodeIndex>();
const edgeIndexes = new WeakMap<WorkflowEdge[], EdgeIndex>();

function nodeIndex(graph: WorkflowGraph): NodeIndex {
  const known = nodeIndexes.get(graph.nodes);
  if (known && known.count === graph.nodes.length) return known;
  const byId = new Map<string, WorkflowStep>();
  for (const node of graph.nodes)
    if (!byId.has(node.id)) byId.set(node.id, node);
  const index = {
    count: graph.nodes.length,
    byId,
    starts: graph.nodes.filter((node) => node.type === 'start'),
  };
  nodeIndexes.set(graph.nodes, index);
  return index;
}

function edgeIndex(graph: WorkflowGraph): EdgeIndex {
  const known = edgeIndexes.get(graph.edges);
  if (known && known.count === graph.edges.length) return known;
  const index: EdgeIndex = {
    count: graph.edges.length,
    out: new Map(),
    in: new Map(),
    walks: new Map(),
  };
  graph.edges.forEach((edge, position) => {
    for (const [map, key] of [
      [index.out, edge.from],
      [index.in, edge.to],
    ] as const) {
      const list = map.get(key);
      if (list) list.push(position);
      else map.set(key, [position]);
    }
  });
  edgeIndexes.set(graph.edges, index);
  return index;
}

export function stepById(graph: WorkflowGraph, id: string) {
  return nodeIndex(graph).byId.get(id);
}

export function childAt(graph: WorkflowGraph, slot: Slot): string | undefined {
  return graph.edges.find((edge) => sameSlot(edge, slot))?.to;
}

export function startsOf(graph: WorkflowGraph): WorkflowStep[] {
  return [...nodeIndex(graph).starts];
}

export const triggerOf = (step: WorkflowStep) =>
  step.config as unknown as WorkflowTrigger;

/** Steps reachable from `id`, level by level, each level in edge order. */
function cachedWalk(
  graph: WorkflowGraph,
  id: string,
  direction: 'up' | 'down',
): Walk {
  const index = edgeIndex(graph);
  const key = `${direction}:${id}`;
  const known = index.walks.get(key);
  if (known) return known;
  const near = direction === 'up' ? index.in : index.out;
  const seen = new Set<string>();
  const order: string[] = [];
  let queue = [id];
  while (queue.length) {
    const hits = queue.flatMap((item) => near.get(item) ?? []);
    hits.sort((left, right) => left - right);
    const next: string[] = [];
    for (const position of hits) {
      const edge = graph.edges[position];
      const far = direction === 'up' ? edge.from : edge.to;
      if (far !== id && !seen.has(far)) {
        seen.add(far);
        order.push(far);
        next.push(far);
      }
    }
    queue = next;
  }
  const result = { order, seen };
  index.walks.set(key, result);
  return result;
}

function walk(
  graph: WorkflowGraph,
  id: string,
  direction: 'up' | 'down',
): string[] {
  return [...cachedWalk(graph, id, direction).order];
}

/** Whether `to` can be reached by following connections from `from`. */
function reaches(graph: WorkflowGraph, from: string, to: string) {
  return cachedWalk(graph, from, 'down').seen.has(to);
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
  // Few steps are starts, so look down from each of them: those walks are
  // shared by every step that asks.
  return nodeIndex(graph).starts.filter(
    (step) => step.id === id || reaches(graph, step.id, id),
  );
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
  return !reaches(graph, to, from);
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
  return { id, graph: { ...graph, nodes, edges } };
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
      ...next,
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

/** A copy beside the step, not connected to anything. */
export function duplicateStep(
  graph: WorkflowGraph,
  id: string,
  offset: number,
): { graph: WorkflowGraph; id: string } | null {
  const step = stepById(graph, id);
  if (!step || step.type === 'start') return null;
  const copy = newStepId(graph, step.type);
  const at = step.position ?? { x: 0, y: 0 };
  let x = at.x + offset;
  const taken = (left: number) =>
    graph.nodes.some(
      ({ position }) =>
        position &&
        Math.abs(position.x - left) < offset / 2 &&
        Math.abs(position.y - at.y) < 60,
    );
  while (taken(x)) x += offset;
  return {
    id: copy,
    graph: {
      ...graph,
      nodes: [
        ...graph.nodes,
        {
          ...step,
          id: copy,
          config: JSON.parse(JSON.stringify(step.config)),
          position: { x, y: at.y },
        },
      ],
    },
  };
}

/** Take a step out of the flow, keeping it on the canvas. */
export function isolateStep(graph: WorkflowGraph, id: string): WorkflowGraph {
  return {
    ...graph,
    edges: graph.edges.filter((edge) => edge.from !== id && edge.to !== id),
  };
}

/**
 * Name for a new constant. Branches running side by side share it, so one step
 * after them reads whichever ran; steps on the same path get their own.
 */
export function constantName(
  graph: WorkflowGraph,
  id: string,
  fallback: string,
): string {
  const names = (step: WorkflowStep) =>
    step.type === 'set'
      ? ((step.config.items as { key?: string }[]) ?? [])
          .map((item) => item.key)
          .filter((key): key is string => Boolean(key))
      : [];
  const others = graph.nodes.filter((step) => step.id !== id);
  const path = new Set([...walk(graph, id, 'up'), ...walk(graph, id, 'down')]);
  const used = new Set(others.filter((s) => path.has(s.id)).flatMap(names));
  const starts = new Set(upstreamStarts(graph, id).map((step) => step.id));
  const shared = others
    .filter(
      (step) =>
        !path.has(step.id) &&
        upstreamStarts(graph, step.id).some((start) => starts.has(start.id)),
    )
    .flatMap(names)
    .find((name) => !used.has(name));
  if (shared) return shared;
  const taken = new Set(others.flatMap(names));
  let name = fallback;
  for (let index = 2; taken.has(name); index += 1) name = `${fallback}${index}`;
  return name;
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
