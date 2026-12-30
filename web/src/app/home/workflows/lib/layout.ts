import type {
  WorkflowGraph,
  WorkflowPosition,
  WorkflowStep,
} from '@/app/infra/entities/api';
import { stepBranches } from './catalog';
import { downstreamIds, startsOf, stepById } from './flow';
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
  // Dense graphs benefit from smaller gutters: cards stay legible while the
  // total footprint and long connector runs shrink substantially.
  const gapX = graph.nodes.length >= 40 ? 24 : GAP_X;
  const gapY = graph.nodes.length >= 40 ? 40 : GAP_Y;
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
        .reduce((sum, child, i) => sum + width(child) + (i ? gapX : 0), 0),
    );
  const x = new Map<string, number>();
  const placeX = (id: string, left: number) => {
    const span = width(id);
    x.set(id, left + span / 2 - NODE_WIDTH / 2);
    const own = owned.get(id)!;
    const inner = own.reduce(
      (sum, child, i) => sum + width(child) + (i ? gapX : 0),
      0,
    );
    let cursor = left + (span - inner) / 2;
    for (const child of own) {
      placeX(child, cursor);
      cursor += width(child) + gapX;
    }
  };
  let left = 0;
  for (const id of roots) {
    placeX(id, left);
    left += width(id) + gapX;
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
          placeY(parent, new Set([...trail, id])) + height(parent) + gapY,
      ),
    );
    y.set(id, value);
    return value;
  };
  graph.nodes.forEach((node) => placeY(node.id, new Set()));

  // A step several paths lead to sits below the middle of them, unless taken.
  const overlaps = (
    id: string,
    candidate: number,
    moving: ReadonlySet<string>,
  ) =>
    graph.nodes.some(
      (other) =>
        other.id !== id &&
        !moving.has(other.id) &&
        Math.abs(x.get(other.id)! - candidate) < NODE_WIDTH + gapX / 2 &&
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
    // A subtree shifts as a unit, so only collisions with stationary nodes
    // matter. Keep centering large merges without treating their own nodes as
    // obstacles or bypassing the collision check.
    const moving = new Set(group);
    if (group.every((id) => !overlaps(id, x.get(id)! + shift, moving))) {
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

/**
 * Give every step a place on the canvas, keeping the ones already placed. New
 * steps go below the step they follow, and what comes after makes room.
 */
export function withPositions(graph: WorkflowGraph): WorkflowGraph {
  const missing = graph.nodes.filter((node) => !positioned(node.position));
  if (!missing.length) return graph;
  if (missing.length === graph.nodes.length) return layout(graph);
  const places = new Map<string, WorkflowPosition>();
  for (const node of graph.nodes)
    if (positioned(node.position)) places.set(node.id, node.position!);
  const height = (id: string) => estimate(graph, id);
  const collides = (id: string, at: WorkflowPosition) =>
    [...places].some(
      ([other, place]) =>
        other !== id &&
        Math.abs(place.x - at.x) < NODE_WIDTH + GAP_X / 2 &&
        place.y < at.y + height(id) + GAP_Y / 2 &&
        at.y < place.y + height(other) + GAP_Y / 2,
    );
  const put = (id: string) => {
    const from = graph.edges.filter(
      (edge) => edge.to === id && places.has(edge.from),
    );
    const next = graph.edges.filter(
      (edge) => edge.from === id && places.has(edge.to),
    );
    let at: WorkflowPosition;
    if (from.length) {
      const parent = from.reduce((low, edge) =>
        places.get(edge.from)!.y > places.get(low.from)!.y ? edge : low,
      ).from;
      const place = places.get(parent)!;
      at = { x: place.x, y: place.y + height(parent) + GAP_Y };
    } else if (next.length) {
      const place = places.get(next[0].to)!;
      at = { x: place.x, y: place.y - height(id) - GAP_Y };
    } else
      at = {
        x:
          Math.max(...[...places.values()].map((place) => place.x)) +
          NODE_WIDTH +
          GAP_X,
        y: Math.min(...[...places.values()].map((place) => place.y)),
      };
    // Steps after it move down together.
    const after = [...downstreamIds(graph, id)].filter(
      (other) => other !== id && places.has(other),
    );
    const top = Math.min(...next.map((edge) => places.get(edge.to)!.y));
    const shift = at.y + height(id) + GAP_Y - top;
    if (from.length && next.length && shift > 0)
      for (const other of after) {
        const place = places.get(other)!;
        places.set(other, { x: place.x, y: Math.round(place.y + shift) });
      }
    for (let tries = 0; tries < 40 && collides(id, at); tries += 1)
      at = { x: at.x + NODE_WIDTH + GAP_X, y: at.y };
    places.set(id, { x: Math.round(at.x), y: Math.round(at.y) });
  };
  const waiting = missing.map((node) => node.id);
  while (waiting.length) {
    const ready = waiting.findIndex((id) =>
      graph.edges.some((edge) => edge.to === id && places.has(edge.from)),
    );
    put(waiting.splice(Math.max(0, ready), 1)[0]);
  }
  return {
    ...graph,
    nodes: graph.nodes.map((node) => {
      const position = places.get(node.id)!;
      return node.position?.x === position.x && node.position?.y === position.y
        ? node
        : { ...node, position };
    }),
  };
}

/** The API also accepts a plain reply as a single text part. Project only
 * this exact equivalent of the text field. Never flatten a multipart message. */
function editableStep(node: WorkflowStep): WorkflowStep {
  const { config } = node;
  if (
    (node.type === 'classify' || node.type === 'extract') &&
    config.input === undefined
  )
    return { ...node, config: { ...config, input: '{{ trigger.text }}' } };
  if (node.type === 'start' && !config.type)
    return { ...node, config: { ...config, type: 'message' } };
  if (node.type === 'reply' || node.type === 'send') {
    const { content, ...fields } = config;
    if (
      Array.isArray(content) &&
      content.length === 1 &&
      content[0]?.type === 'text' &&
      typeof content[0].text === 'string' &&
      Object.keys(content[0]).length === 2 &&
      !fields.image &&
      !fields.voice &&
      fields.text === undefined
    )
      return { ...node, config: { ...fields, text: content[0].text } };
  }
  return node;
}

/** Bring a stored or imported graph into the shape the canvas edits. */
export function normalize(graph: WorkflowGraph): WorkflowGraph {
  return withPositions({ ...graph, nodes: graph.nodes.map(editableStep) });
}
