import type { WorkflowGraph, WorkflowPosition } from '@/app/infra/entities/api';
import { stepBranches } from './catalog';
import { startsOf, stepById } from './flow';
import { inputFields, visibleOutputs } from './ports';

export const NODE_WIDTH = 264;
const GAP_X = 56;
const GAP_Y = 72;

export type Sizes = Record<string, number | undefined>;

/** Rough height of a step's card before it has been measured. */
function estimate(graph: WorkflowGraph, id: string) {
  const step = stepById(graph, id)!;
  const rows =
    inputFields(step).length + visibleOutputs(graph, step, false).keys.length;
  const branches = stepBranches(step, '', () => '') ? 34 : 0;
  return 62 + rows * 24 + (rows ? 12 : 0) + branches;
}

/** Tidy top-down layout: one column group per start, merges below all parents. */
export function layout(graph: WorkflowGraph, sizes: Sizes = {}): WorkflowGraph {
  const height = (id: string) => sizes[id] ?? estimate(graph, id);
  const children = (id: string) => {
    const step = stepById(graph, id)!;
    const order =
      stepBranches(step, '', () => '')?.map((branch) => branch.id) ?? [];
    return graph.edges
      .filter((edge) => edge.from === id && stepById(graph, edge.to))
      .sort(
        (left, right) =>
          order.indexOf(left.branch ?? '') - order.indexOf(right.branch ?? ''),
      )
      .map((edge) => edge.to);
  };
  const parents = (id: string) =>
    graph.edges.filter((edge) => edge.to === id).map((edge) => edge.from);

  // Spanning forest: each step belongs to the first flow that reaches it.
  const owned = new Map<string, string[]>();
  const visited = new Set<string>();
  const visit = (id: string) => {
    visited.add(id);
    const own: string[] = [];
    for (const child of children(id)) {
      if (visited.has(child)) continue;
      own.push(child);
      visit(child);
    }
    owned.set(id, own);
  };
  const roots: string[] = [];
  const root = (id: string) => {
    if (visited.has(id)) return;
    roots.push(id);
    visit(id);
  };
  startsOf(graph).forEach((step) => root(step.id));
  graph.nodes
    .filter((node) => !parents(node.id).length)
    .forEach((node) => root(node.id));
  graph.nodes.forEach((node) => root(node.id));

  const width = (id: string): number =>
    Math.max(
      NODE_WIDTH,
      owned
        .get(id)!
        .reduce((sum, child, i) => sum + width(child) + (i ? GAP_X : 0), 0),
    );
  const x = new Map<string, number>();
  const placeX = (id: string, left: number) => {
    const span = width(id);
    x.set(id, left + span / 2 - NODE_WIDTH / 2);
    const own = owned.get(id)!;
    const inner = own.reduce(
      (sum, child, i) => sum + width(child) + (i ? GAP_X : 0),
      0,
    );
    let cursor = left + (span - inner) / 2;
    for (const child of own) {
      placeX(child, cursor);
      cursor += width(child) + GAP_X;
    }
  };
  let left = 0;
  for (const id of roots) {
    placeX(id, left);
    left += width(id) + GAP_X;
  }

  const y = new Map<string, number>();
  const placeY = (id: string, trail: Set<string>): number => {
    const known = y.get(id);
    if (known !== undefined) return known;
    if (trail.has(id)) return 0;
    const value = Math.max(
      0,
      ...parents(id).map(
        (parent) =>
          placeY(parent, new Set([...trail, id])) + height(parent) + GAP_Y,
      ),
    );
    y.set(id, value);
    return value;
  };
  graph.nodes.forEach((node) => placeY(node.id, new Set()));

  // A step several paths lead to sits below the middle of them, unless taken.
  const overlaps = (id: string, candidate: number) =>
    graph.nodes.some(
      (other) =>
        other.id !== id &&
        Math.abs(x.get(other.id)! - candidate) < NODE_WIDTH + GAP_X / 2 &&
        y.get(other.id)! < y.get(id)! + height(id) &&
        y.get(id)! < y.get(other.id)! + height(other.id),
    );
  for (const node of graph.nodes) {
    const from = parents(node.id);
    if (from.length < 2) continue;
    const middle =
      from.reduce((sum, parent) => sum + x.get(parent)!, 0) / from.length;
    const shift = middle - x.get(node.id)!;
    const group: string[] = [];
    const collect = (id: string) => {
      group.push(id);
      owned.get(id)!.forEach(collect);
    };
    collect(node.id);
    if (
      group.every(
        (id) => !overlaps(id, x.get(id)! + shift) || group.length > 12,
      )
    ) {
      group.forEach((id) => x.set(id, x.get(id)! + shift));
    }
  }
  return {
    ...graph,
    nodes: graph.nodes.map((node) => ({
      ...node,
      position: {
        x: Math.round(x.get(node.id)!),
        y: Math.round(y.get(node.id)!),
      },
    })),
  };
}

const positioned = (position?: WorkflowPosition) =>
  Number.isFinite(position?.x) && Number.isFinite(position?.y);

/** Give every step a place on the canvas, keeping the ones already placed. */
export function withPositions(graph: WorkflowGraph): WorkflowGraph {
  const missing = graph.nodes.filter((node) => !positioned(node.position));
  if (!missing.length) return graph;
  if (missing.length === graph.nodes.length) return layout(graph);
  const right = Math.max(
    ...graph.nodes
      .filter((node) => positioned(node.position))
      .map((node) => node.position!.x),
  );
  let index = 0;
  return {
    ...graph,
    nodes: graph.nodes.map((node) =>
      positioned(node.position)
        ? node
        : {
            ...node,
            position: { x: right + NODE_WIDTH + GAP_X, y: 160 * index++ },
          },
    ),
  };
}
