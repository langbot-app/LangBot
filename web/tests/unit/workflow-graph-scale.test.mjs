import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const icons = new Proxy({}, { get: () => null, has: () => true });
const load = (name) =>
  loadTs(
    new URL(`../../src/app/home/workflows/lib/${name}.ts`, import.meta.url),
    { 'lucide-react': icons },
  );
const flow = load('flow');
const ports = load('ports');

/** The chain from #3631: a start, then `size` LLM steps each reading the last. */
function chain(size) {
  const nodes = [
    { id: 'start', type: 'start', name: 'Start', config: { type: 'message' } },
  ];
  const edges = [];
  let previous = 'start';
  for (let index = 0; index < size; index += 1) {
    const id = `llm_${index}`;
    nodes.push({
      id,
      type: 'llm',
      name: id,
      config: {
        prompt: index === 0 ? '{{ trigger.text }}' : `{{ ${previous}.text }}`,
      },
    });
    edges.push({ from: previous, to: id });
    previous = id;
  }
  return { nodes, edges };
}

// The search the helpers used before they kept an index, kept as the reference.
function reference(graph, id, direction) {
  const seen = [];
  let queue = [id];
  while (queue.length) {
    const next = [];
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

function randomGraph(random) {
  const size = 2 + random(20);
  const nodes = [];
  for (let index = 0; index < size; index += 1)
    nodes.push(
      index < 1 + random(3)
        ? { id: `s${index}`, type: 'start', name: '', config: {} }
        : { id: `n${index}`, type: 'llm', name: '', config: {} },
    );
  // Graphs written through the API may hold loops and repeated connections.
  const edges = Array.from({ length: random(size * 3) }, () => ({
    from: nodes[random(size)].id,
    to: nodes[random(size)].id,
  }));
  return { nodes, edges };
}

test('graph searches find the same steps in the same order as before', () => {
  let seed = 3631;
  const random = (limit) => {
    seed = (seed * 1103515245 + 12345) % 2147483648;
    return seed % limit;
  };
  for (let round = 0; round < 500; round += 1) {
    const graph = randomGraph(random);
    const starts = graph.nodes.filter((node) => node.type === 'start');
    for (const { id } of graph.nodes) {
      const up = reference(graph, id, 'up');
      const runs = [...up].reverse();
      assert.deepEqual(
        flow.downstreamIds(graph, id),
        reference(graph, id, 'down'),
      );
      assert.deepEqual(
        flow.upstreamSteps(graph, id).map((step) => step.id),
        [
          ...runs.filter((item) => item.startsWith('s')),
          ...runs.filter((item) => item.startsWith('n')),
        ],
      );
      const before = new Set([id, ...up]);
      assert.deepEqual(
        flow.upstreamStarts(graph, id),
        starts.filter((start) => before.has(start.id)),
      );
    }
  }
});

test('an edited graph is searched again, and results can be changed safely', () => {
  const base = chain(3);
  const cut = flow.disconnect(base, { from: 'llm_0' });
  assert.deepEqual(flow.downstreamIds(base, 'start'), [
    'llm_0',
    'llm_1',
    'llm_2',
  ]);
  assert.deepEqual(flow.downstreamIds(cut, 'start'), ['llm_0']);
  assert.deepEqual(flow.upstreamStarts(cut, 'llm_2'), []);
  assert.equal(flow.canConnect(cut, 'llm_2', 'llm_0'), true);
  assert.equal(flow.canConnect(base, 'llm_2', 'llm_0'), false);

  flow.downstreamIds(base, 'start').pop();
  flow.upstreamSteps(base, 'llm_2').reverse();
  flow.startsOf(base).pop();
  assert.deepEqual(flow.downstreamIds(base, 'start'), [
    'llm_0',
    'llm_1',
    'llm_2',
  ]);
  assert.deepEqual(
    flow.upstreamSteps(base, 'llm_2').map((step) => step.id),
    ['start', 'llm_0', 'llm_1'],
  );
  assert.equal(flow.startsOf(base).length, 1);
});

// Each edit makes a new graph, so every run starts from fresh ones. Sizes take
// turns and the best round counts, so other work on the machine evens out.
function growth(work) {
  const best = new Map([
    [200, Infinity],
    [400, Infinity],
  ]);
  for (let round = 0; round < 8; round += 1)
    for (const size of best.keys()) {
      const graphs = Array.from({ length: 10 }, () => chain(size));
      const started = performance.now();
      for (const graph of graphs) work(graph);
      best.set(size, Math.min(best.get(size), performance.now() - started));
    }
  return best.get(400) / best.get(200);
}

const colors = (graph) =>
  graph.nodes.map((step) => flow.upstreamStarts(graph, step.id)[0]?.id);

test('data links and start colours grow about linearly with the flow', () => {
  assert.equal(ports.dataLinks(chain(400)).length, 400);
  assert.deepEqual(new Set(colors(chain(400))), new Set(['start']));
  for (const work of [ports.dataLinks, colors]) {
    const ratio = growth(work);
    // Twice the steps costs about twice the time; it was 7 to 10 times.
    assert.ok(ratio < 3, `400 steps cost ${ratio.toFixed(1)}x 200 steps`);
  }
});
