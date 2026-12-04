import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const icons = new Proxy({}, { get: () => null, has: () => true });
const load = (path, extra = {}) =>
  loadTs(new URL(`../../src/app/home/${path}.ts`, import.meta.url), {
    'lucide-react': icons,
    ...extra,
  });
const { previewDraft } = load('workflows/lib/draft');
const { withPositions, NODE_WIDTH } = load('workflows/lib/layout');

const step = (id, type, config = {}) => ({ id, type, name: id, config });
const empty = {
  nodes: [
    {
      ...step('start', 'start', { type: 'message' }),
      position: { x: 0, y: 0 },
    },
  ],
  edges: [],
};
const draft = (changes) => ({
  nodes: [],
  remove: [],
  writing: null,
  done: false,
  ...changes,
});
const at = (graph, id) => graph.nodes.find((node) => node.id === id)?.position;

const STEPS = [
  step('start', 'start', { type: 'event', events: ['group.member_joined'] }),
  step('c', 'condition', {
    cases: [{ id: 'a', rules: [{ left: '{{ start.text }}', op: 'eq' }] }],
  }),
  step('x', 'reply', { text: 'X' }),
  step('y', 'reply', { text: 'Y' }),
];
const EDGES = [
  { from: 'start', to: 'c' },
  { from: 'c', to: 'x', branch: 'a' },
  { from: 'c', to: 'y', branch: 'else' },
];

test('a new workflow grows without its steps changing columns', () => {
  const whole = previewDraft(empty, draft({ nodes: STEPS, edges: EDGES }));
  assert.equal(whole.graph.edges.length, 3);
  for (let count = 2; count <= STEPS.length; count += 1) {
    const { graph } = previewDraft(
      empty,
      draft({ nodes: STEPS.slice(0, count), edges: EDGES }),
    );
    assert.equal(graph.nodes.length, count);
    // Connections to steps that are not there yet wait for them.
    assert.equal(graph.edges.length, count - 1);
    for (const node of graph.nodes)
      assert.equal(at(graph, node.id).x, at(whole.graph, node.id).x);
  }
});

test('without connections, steps follow in the order they were written', () => {
  const { graph } = previewDraft(empty, draft({ nodes: STEPS.slice(0, 3) }));
  assert.deepEqual(
    graph.edges.map((edge) => [edge.from, edge.to, edge.branch]),
    [
      ['start', 'c', undefined],
      ['c', 'x', 'a'],
    ],
  );
});

const saved = {
  nodes: [
    { ...STEPS[0], position: { x: 40, y: 0 } },
    { ...STEPS[2], position: { x: 40, y: 220 } },
    { ...STEPS[3], position: { x: 700, y: 50 } },
  ],
  edges: [{ from: 'start', to: 'x' }],
  settings: [{ key: 'k', type: 'text', value: 'v' }],
};

test('a change keeps every other step where and as it is', () => {
  const result = previewDraft(
    saved,
    draft({
      nodes: [step('x', 'reply', { text: 'New' }), step('n', 'set', {})],
      remove: ['y'],
      edges: [
        { from: 'start', to: 'n' },
        { from: 'n', to: 'x' },
      ],
    }),
  );
  assert.deepEqual(
    result.graph.nodes.map((node) => node.id),
    ['start', 'x', 'n'],
  );
  assert.equal(result.graph.nodes[0], saved.nodes[0]);
  assert.deepEqual([...result.changed].sort(), ['n', 'x']);
  assert.deepEqual(result.graph.settings, saved.settings);
  assert.equal(at(result.graph, 'start').y, 0);
  // Put in between: what follows moved down, in its column.
  assert.equal(at(result.graph, 'n').x, 40);
  assert.ok(at(result.graph, 'x').y > at(result.graph, 'n').y);
  assert.equal(at(result.graph, 'x').x, 40);
  // Nothing of the saved workflow was touched.
  assert.equal(saved.nodes[1].config.text, 'X');
  assert.deepEqual(saved.nodes[1].position, { x: 40, y: 220 });
});

test('a step being rewritten keeps its parts until the new ones are there', () => {
  const writing = step('x', 'reply', { text: 'Ne' });
  const result = previewDraft(
    {
      ...saved,
      nodes: [
        saved.nodes[0],
        {
          ...saved.nodes[1],
          config: { text: 'X', quote: true },
        },
      ],
    },
    draft({ writing }),
  );
  assert.equal(result.writing, 'x');
  assert.deepEqual(result.graph.nodes.find((node) => node.id === 'x').config, {
    text: 'Ne',
    quote: true,
  });
});

test('nonsense a model may write is left out', () => {
  const result = previewDraft(
    empty,
    draft({
      nodes: [
        step('c', 'condition', { cases: 'x' }),
        step('d', 'condition', { cases: [null, { id: 'a', rules: 3 }] }),
        step('e', 'nothing', {}),
        { id: 'f', type: 'reply', name: 'f', config: null },
        step('g', 'agent', { instructions: 'Hi' }),
        step('h', 'start', { type: 'event', events: 'x' }),
      ],
      edges: [null, { from: 1 }, { from: 'c', to: 'gone' }],
    }),
  );
  assert.deepEqual(
    result.graph.nodes.map((node) => node.id),
    ['c', 'd', 'f', 'g', 'h'],
  );
  assert.deepEqual(result.graph.edges, []);
  const config = (id) =>
    result.graph.nodes.find((node) => node.id === id).config;
  assert.deepEqual(config('d').cases, [{ id: 'a', rules: [] }]);
  assert.deepEqual(config('h').events, []);
  assert.ok(config('g').agent.runner.id);
});

test('new steps never land on others', () => {
  const graph = withPositions({
    nodes: [
      ...saved.nodes,
      step('a', 'reply', {}),
      step('b', 'reply', {}),
      step('z', 'reply', {}),
    ],
    edges: [
      { from: 'start', to: 'x' },
      { from: 'start', to: 'a' },
      { from: 'start', to: 'b' },
    ],
  });
  const places = graph.nodes.map((node) => node.position);
  for (let i = 0; i < places.length; i += 1)
    for (let j = 0; j < i; j += 1)
      assert.ok(
        Math.abs(places[i].x - places[j].x) >= NODE_WIDTH ||
          Math.abs(places[i].y - places[j].y) > 60,
        `${graph.nodes[i].id} on ${graph.nodes[j].id}`,
      );
});

test('pieces of drafts arrive in order, late or twice', () => {
  globalThis.window = { matchMedia: () => ({ matches: true }) };
  let read;
  const store = load('components/assistant/workflow-draft', {
    react: {
      useSyncExternalStore: (_, snapshot) => {
        read = snapshot;
        return snapshot();
      },
    },
  });
  const look = () => {
    store.useWorkflowDraft('w');
    return read();
  };
  const ids = () => look()?.nodes.map((node) => node.id);
  const piece = (id, version, changes = {}) =>
    store.applyDraft({ id, version, done: false, nodes: [], ...changes });

  piece('c1', 1);
  assert.equal(look(), null);
  piece('c1', 2, { workflow_uuid: 'w', edges: EDGES });
  piece('c1', 4, { nodes: STEPS.slice(0, 2), writing: STEPS[2] });
  piece('c1', 3, { nodes: [step('late', 'reply')] });
  assert.deepEqual(ids(), ['start', 'c']);
  assert.equal(look().writing.id, 'x');
  piece('c1', 5, { nodes: [STEPS[2]], done: true });
  assert.ok(look().done);
  // The next draft replaces it step by step, without emptying the canvas.
  piece('c2', 1);
  assert.deepEqual(ids(), ['start', 'c', 'x']);
  piece('c2', 2, { nodes: [STEPS[0]] });
  assert.deepEqual(ids(), ['start', 'c', 'x']);
  piece('c2', 3, { workflow_uuid: 'w', done: true });
  assert.deepEqual(ids(), ['start']);
  store.dismissDraft('w');
  assert.equal(look(), null);
  piece('c3', 1, { workflow_uuid: 'w' });
  assert.equal(look(), null);
  store.clearDraft();
  piece('c4', 1, { workflow_uuid: 'w', nodes: STEPS.slice(0, 1) });
  assert.deepEqual(ids(), ['start']);
  // A finished draft that names no workflow is another, new one.
  piece('c5', 1, { nodes: STEPS, done: true });
  assert.equal(look(), null);
  store.clearDraft();
});

test('the start of an empty workflow gives way to the ones it is built with', () => {
  const join = step('join', 'start', {
    type: 'event',
    events: ['group.member_joined'],
  });
  const ids = (changes) =>
    previewDraft(empty, draft(changes)).graph.nodes.map((node) => node.id);
  assert.deepEqual(ids({ nodes: [join] }), ['join']);
  assert.deepEqual(
    ids({ nodes: [join], edges: [{ from: 'start', to: 'x' }] }),
    ['start', 'join'],
  );
  assert.deepEqual(ids({ nodes: [STEPS[2]] }), ['start', 'x']);
  assert.deepEqual(ids({}), ['start']);
});
