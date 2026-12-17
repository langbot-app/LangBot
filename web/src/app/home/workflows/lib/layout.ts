import type { WorkflowGraph, WorkflowPosition } from '@/app/infra/entities/api';
import { stepBranches } from './catalog';
import { downstreamIds, stepById } from './flow';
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

/** Compact layered layout with sibling order adjusted to reduce long crossings. */
export function layout(graph: WorkflowGraph, sizes: Sizes = {}): WorkflowGraph {
  const height = (id: string) => sizes[id] ?? estimate(graph, id);
  // Dense graphs benefit from smaller gutters: cards stay legible while the
  // total footprint and long connector runs shrink substantially.
  const gapX = GAP_X;
  const gapY = GAP_Y;
  const ids = graph.nodes.map((node) => node.id);
  const order = new Map(ids.map((id, index) => [id, index]));
  const parents = new Map(ids.map((id) => [id, [] as string[]]));
  const children = new Map(ids.map((id) => [id, [] as string[]]));
  for (const edge of graph.edges) {
    if (!parents.has(edge.to) || !children.has(edge.from)) continue;
    parents.get(edge.to)!.push(edge.from);
    children.get(edge.from)!.push(edge.to);
  }
  ids.forEach((id) => {
    parents.set(id, [...new Set(parents.get(id)!)]);
    children.set(id, [...new Set(children.get(id)!)]);
  });

  // Longest-path ranks keep every edge moving down while sharing rows where
  // possible, instead of reserving an entire subtree-width for each branch.
  const indegree = new Map(ids.map((id) => [id, parents.get(id)!.length]));
  const rank = new Map(ids.map((id) => [id, 0]));
  const queue = ids.filter((id) => indegree.get(id) === 0);
  for (let cursor = 0; cursor < queue.length; cursor += 1) {
    const id = queue[cursor];
    for (const child of children.get(id)!) {
      rank.set(child, Math.max(rank.get(child)!, rank.get(id)! + 1));
      indegree.set(child, indegree.get(child)! - 1);
      if (indegree.get(child) === 0) queue.push(child);
    }
  }
  const topologicalOrder = queue.slice();
  // Keep malformed cyclic imports deterministic; editable graphs are acyclic.
  ids.forEach((id, index) => {
    if (indegree.get(id)! > 0) {
      rank.set(id, index + 1);
      topologicalOrder.push(id);
    }
  });

  // Assign logical regions to starts, fork branches, and merged paths. A merge
  // starts a fresh region so its descendants are not arbitrarily grouped with
  // whichever branch happened to be visited first.
  const region = new Map<string, number[]>();
  let nextRegion = 0;
  for (const id of topologicalOrder) {
    const parentsOfNode = parents.get(id)!;
    if (!parentsOfNode.length) {
      region.set(id, [nextRegion++]);
      continue;
    }
    const parentRegions = parentsOfNode.map((parent) => region.get(parent)!);
    const parentRegion = parentRegions[0];
    const sameRegion = parentRegions.every(
      (candidate) =>
        candidate.length === parentRegion.length &&
        candidate.every((part, index) => part === parentRegion[index]),
    );
    if (!sameRegion) region.set(id, [nextRegion++]);
    else {
      const parent = parentsOfNode[0];
      const siblings = children.get(parent)!;
      region.set(
        id,
        siblings.length > 1
          ? [...parentRegion, siblings.indexOf(id)]
          : parentRegion,
      );
    }
  }

  const maxRank = Math.max(0, ...rank.values());
  const layers = Array.from({ length: maxRank + 1 }, () => [] as string[]);
  ids.forEach((id) => layers[rank.get(id)!].push(id));
  const layerIndex = new Map<string, number>();
  const compareRegions = (left: string, right: string) => {
    const leftRegion = region.get(left)!;
    const rightRegion = region.get(right)!;
    for (
      let index = 0;
      index < Math.min(leftRegion.length, rightRegion.length);
      index += 1
    )
      if (leftRegion[index] !== rightRegion[index])
        return leftRegion[index] - rightRegion[index];
    return leftRegion.length - rightRegion.length;
  };
  const refreshIndexes = () =>
    layers.forEach((layer) =>
      layer.forEach((id, index) => layerIndex.set(id, index)),
    );
  refreshIndexes();
  const neighbors = (id: string, adjacent: Map<string, string[]>) =>
    adjacent.get(id)!.filter((other) => layerIndex.has(other));
  // Reorder layers around adjacent nodes to reduce edge lengths and crossings.
  for (let pass = 0; pass < 4; pass += 1) {
    const sweep =
      pass % 2 === 0
        ? layers.map((_, index) => index).slice(1)
        : layers
            .map((_, index) => index)
            .slice(0, -1)
            .reverse();
    for (const layerNumber of sweep) {
      const adjacent = pass % 2 === 0 ? parents : children;
      const stable = new Map(
        layers[layerNumber].map((id, index) => [id, index]),
      );
      layers[layerNumber].sort((left, right) => {
        const regionOrder = compareRegions(left, right);
        if (regionOrder) return regionOrder;
        const average = (id: string) => {
          const peers = neighbors(id, adjacent);
          return peers.length
            ? peers.reduce((sum, peer) => sum + layerIndex.get(peer)!, 0) /
                peers.length
            : stable.get(id)!;
        };
        return (
          average(left) - average(right) ||
          stable.get(left)! - stable.get(right)!
        );
      });
      refreshIndexes();
    }
  }

  const x = new Map<string, number>();
  const y = new Map<string, number>();
  let top = 0;
  for (let layerNumber = 0; layerNumber <= maxRank; layerNumber += 1) {
    const layer = layers[layerNumber];
    const gaps = Math.max(0, layer.length - 1) * gapX;
    const rowWidth = layer.length * NODE_WIDTH + gaps;
    const parentCenters = layer.flatMap((id) =>
      parents.get(id)!.map((parent) => x.get(parent)! + NODE_WIDTH / 2),
    );
    const center = parentCenters.length
      ? parentCenters.reduce((sum, value) => sum + value, 0) /
        parentCenters.length
      : rowWidth / 2;
    let left = center - rowWidth / 2;
    const rowHeight = Math.max(0, ...layer.map(height));
    for (let index = 0; index < layer.length; index += 1) {
      const id = layer[index];
      x.set(id, left);
      y.set(id, top);
      left += NODE_WIDTH + gapX;
    }
    top += rowHeight + gapY;
  }
  const minX = Math.min(0, ...x.values());
  if (minX < 0) x.forEach((value, id) => x.set(id, value - minX));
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

/** Bring a stored or imported graph into the shape the canvas edits. */
export function normalize(graph: WorkflowGraph): WorkflowGraph {
  return withPositions({
    ...graph,
    nodes: graph.nodes.map((node) =>
      (node.type === 'classify' || node.type === 'extract') &&
      node.config.input === undefined
        ? { ...node, config: { ...node.config, input: '{{ trigger.text }}' } }
        : node.type === 'start' && !node.config.type
          ? { ...node, config: { ...node.config, type: 'message' } }
          : node,
    ),
  });
}
