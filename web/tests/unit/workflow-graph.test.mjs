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
const platform = load('platform');
const types = load('types');
const template = load('template');
const { gutterRoute, roundedPath } = load('route');
const { layout, withPositions, NODE_WIDTH } = load('layout');

const start = (id, config) => ({ id, type: 'start', name: '', config });
const step = (id, type, config) => ({ id, type, name: id, config });

function graph() {
  return {
    nodes: [
      start('msg', { type: 'message' }),
      start('join', { type: 'event', events: ['group.member_joined'] }),
      step('cond', 'condition', {
        cases: [
          {
            id: 'a',
            rules: [{ left: '{{ msg.text }}', op: 'equals', right: 'x' }],
          },
        ],
      }),
      step('http', 'http', {
        method: 'GET',
        url: 'https://x/?q={{ msg.text }}',
      }),
      step('reply', 'reply', {
        text: 'Hi {{ trigger.sender_name }} {% for i in http.json.items %}{{ i }}{% endfor %}',
      }),
    ],
    edges: [
      { from: 'msg', to: 'cond' },
      { from: 'cond', branch: 'a', to: 'http' },
      { from: 'cond', branch: 'else', to: 'reply' },
      { from: 'http', to: 'reply' },
      { from: 'join', to: 'reply' },
    ],
  };
}

test('variable lines come from the references steps use', () => {
  const links = ports
    .dataLinks(graph())
    .map(
      (l) =>
        `${l.source}.${l.key}>${l.target}.${l.field}${l.simple ? '' : ' expr'}`,
    );
  assert.deepEqual(links.sort(), [
    'http.json>reply.text expr',
    'join.sender_name>reply.text',
    'msg.sender_name>reply.text',
    'msg.text>cond.cases.0.rules.0.left',
    'msg.text>http.url',
  ]);
});

test('dragging an output inserts a reference and removing the line drops it', () => {
  const base = graph();
  // A value every start has is read from whichever start fired.
  const [msg] = base.nodes;
  assert.equal(
    ports.referenceFor(base, msg, 'sender_name', 'reply'),
    'trigger.sender_name',
  );
  assert.equal(ports.referenceFor(base, msg, 'text', 'http'), 'msg.text');
  assert.equal(ports.referenceFor(base, base.nodes[3], 'json', 'cond'), null);
  const added = ports.addReference(base, 'http', 'url', 'msg.sender_id');
  assert.equal(
    added.nodes[3].config.url,
    'https://x/?q={{ msg.text }} {{ msg.sender_id }}',
  );
  const removed = ports.removeReference(added, 'http', 'url', 'msg.sender_id');
  assert.deepEqual(removed, base);
  const nested = ports.addReference(
    base,
    'cond',
    'cases.0.rules.0.left',
    'msg.sender_id',
  );
  assert.equal(
    nested.nodes[2].config.cases[0].rules[0].left,
    // A comparison looks at one value, so the new one takes its place.
    '{{ msg.sender_id }}',
  );
  assert.equal(base.nodes[2].config.cases[0].rules[0].left, '{{ msg.text }}');
});

test('attached media stays in the message when a variable changes', () => {
  const node = step('r', 'reply', {
    text: 'a',
    image: 'i',
    content: [{ type: 'text', text: 'a' }],
  });
  assert.deepEqual(ports.writeField(node, 'text', 'b').content, [
    { type: 'text', text: 'b' },
    { type: 'image', ref: 'i' },
  ]);
  const authored = { content: [{ type: 'at', user_id: '1' }] };
  assert.deepEqual(
    flow.withContent(step('r', 'reply', authored), authored),
    authored,
  );
});

test('connections stay acyclic and one slot leads to one step', () => {
  const base = graph();
  assert.equal(flow.canConnect(base, 'reply', 'cond'), false);
  assert.equal(flow.canConnect(base, 'reply', 'msg'), false);
  assert.equal(flow.canConnect(base, 'http', 'reply'), true);
  const next = flow.connect(base, { from: 'cond', branch: 'a' }, 'reply');
  assert.equal(flow.childAt(next, { from: 'cond', branch: 'a' }), 'reply');
  assert.equal(next.edges.length, base.edges.length);
  assert.deepEqual(
    flow.upstreamStarts(base, 'reply').map((item) => item.id),
    ['msg', 'join'],
  );
});

test('adding on a line keeps what followed, removing joins the neighbours', () => {
  const base = withPositions(graph());
  const { graph: added, id } = flow.addStep(
    base,
    'random',
    '',
    { x: 0, y: 0 },
    { from: 'http' },
  );
  assert.equal(flow.childAt(added, { from: 'http' }), id);
  assert.equal(flow.childAt(added, { from: id }), 'reply');
  const removed = flow.removeSteps(added, [id]);
  assert.equal(flow.childAt(removed, { from: 'http' }), 'reply');
  // A removed branching step leaves its branches on the canvas.
  const cut = flow.removeSteps(base, ['cond']);
  assert.deepEqual(
    cut.edges.map((edge) => `${edge.from}>${edge.to}`),
    ['http>reply', 'join>reply'],
  );
  assert.equal(flow.removeSteps(cut, ['msg', 'join']).nodes.length, 3);
});

test('each selected event becomes a start', () => {
  const { graph: next, ids } = flow.addStarts(withPositions(graph()), [
    { type: 'event', events: ['friend.added'] },
    { type: 'event', events: ['bot.muted'] },
  ]);
  assert.deepEqual(ids, ['start', 'start_2']);
  assert.equal(flow.startsOf(next).length, 4);
  const xs = flow.startsOf(next).map((item) => item.position.x);
  assert.equal(new Set(xs).size, 4);
});

test('layout places steps below their parents without overlaps', () => {
  const placed = layout(graph());
  const at = Object.fromEntries(
    placed.nodes.map((node) => [node.id, node.position]),
  );
  for (const edge of placed.edges)
    assert.ok(at[edge.to].y > at[edge.from].y, `${edge.from} > ${edge.to}`);
  for (const a of placed.nodes)
    for (const b of placed.nodes)
      if (a.id < b.id && Math.abs(a.position.y - b.position.y) < 40)
        assert.ok(Math.abs(a.position.x - b.position.x) >= NODE_WIDTH);
  // Placed steps stay put; only new ones are given a place.
  const extra = withPositions({
    ...placed,
    nodes: [...placed.nodes, step('new', 'reply', { text: '' })],
  });
  assert.deepEqual(extra.nodes.slice(0, -1), placed.nodes);
  assert.ok(Number.isFinite(extra.nodes.at(-1).position.x));
});

test('variable lines stay off the cards between two steps of a column', () => {
  const cards = [0, 200, 400].map((top) => ({
    left: 0,
    right: 264,
    top,
    bottom: top + 120,
  }));
  const points = gutterRoute({ x: 264, y: 60 }, { x: 0, y: 460 }, 400);
  for (let i = 1; i < points.length; i += 1) {
    const [a, b] = [points[i - 1], points[i]];
    for (const card of cards)
      assert.ok(
        Math.max(a.x, b.x) <= card.left ||
          Math.min(a.x, b.x) >= card.right ||
          Math.max(a.y, b.y) <= card.top ||
          Math.min(a.y, b.y) >= card.bottom,
        `segment ${i} crosses the card at ${card.top}`,
      );
  }
  assert.match(roundedPath(points), /^M264,60 L.* L0,460$/);

  // A card beside the column is passed on its far side.
  const beside = { left: 250, right: 514, top: 200, bottom: 320 };
  const around = gutterRoute({ x: 264, y: 60 }, { x: 0, y: 460 }, 400, 0, [
    beside,
  ]);
  assert.ok(around[1].x > beside.right);
});

test('adapter APIs come from the manifest shape', () => {
  assert.deepEqual(
    platform.adapterApis({
      required: ['send_message'],
      optional: ['mute_member'],
    }),
    ['send_message', 'mute_member'],
  );
  assert.deepEqual(platform.adapterApis(undefined), []);
});

/** Group and private messages get their own constant, then share one reply. */
function greeting() {
  const set = (id, key, value) =>
    step(id, 'set', { items: [{ key, type: 'text', value }] });
  return {
    nodes: [
      start('msg', { type: 'message' }),
      step('cond', 'condition', {
        cases: [
          {
            id: 'a',
            rules: [{ left: '{{ msg.is_group }}', op: 'is_true', right: '' }],
          },
        ],
      }),
      set('set_1', 'called', 'group'),
      set('set_2', 'called', 'private'),
      step('reply', 'reply', { text: 'Hi {{ memory.run.called }}' }),
    ],
    edges: [
      { from: 'msg', to: 'cond' },
      { from: 'cond', branch: 'a', to: 'set_1' },
      { from: 'cond', branch: 'else', to: 'set_2' },
      { from: 'set_1', to: 'reply' },
      { from: 'set_2', to: 'reply' },
    ],
  };
}

test('every output has a plain kind that follows its references', () => {
  const base = greeting();
  const kind = (path, id = 'reply') => types.pathInfo(base, id, path).type;
  assert.equal(kind('msg.is_group'), 'boolean');
  assert.equal(kind('trigger.is_group'), 'boolean');
  assert.equal(kind('msg.text'), 'text');
  assert.equal(kind('msg.images'), 'list');
  assert.equal(kind('msg.voice'), 'voice');
  assert.equal(kind('gone.text'), 'any');
  assert.deepEqual(
    types
      .pathInfo(base, 'reply', 'msg.chat_type')
      .choices.map((item) => item.value),
    ['group', 'private'],
  );
  assert.deepEqual(
    types
      .pathInfo(base, 'reply', 'memory.run.called')
      .choices.map((item) => item.value),
    ['group', 'private'],
  );
  const of = (type, config, key) =>
    types.outputInfo(base, step('x', type, config), key).type;
  assert.equal(
    of('extract', { fields: [{ key: 'n', type: 'number' }] }, 'n'),
    'number',
  );
  assert.equal(of('random', { mode: 'number' }, 'value'), 'number');
  assert.equal(of('http', {}, 'json'), 'any');
  assert.equal(of('transform', { mode: 'split' }, 'value'), 'list');
  assert.equal(
    of(
      'remember',
      { scope: 'user', items: [{ key: 'n', op: 'increment' }] },
      'memory.user.n',
    ),
    'number',
  );
  assert.equal(
    types.templateInfo(base, 'reply', '{{ msg.is_group }}').type,
    'boolean',
  );
  assert.equal(
    types.templateInfo(base, 'reply', 'x {{ msg.is_group }}').type,
    'text',
  );
});

test('a comparison fits the variable it looks at', () => {
  assert.deepEqual(types.conditionOps({ type: 'boolean' }), [
    'is_true',
    'is_false',
  ]);
  assert.deepEqual(
    types.fitRule(
      { type: 'boolean' },
      { left: 'l', op: 'contains', right: 'x' },
    ),
    { left: 'l', op: 'is_true', right: '' },
  );
  const kept = { left: 'l', op: 'equals', right: '3' };
  assert.equal(types.fitRule({ type: 'number' }, kept), kept);
  assert.equal(
    types.fitRule({ type: 'text', choices: [{ value: 'a' }] }, kept).right,
    '',
  );
  const base = greeting();
  base.nodes[1].config.cases[0].rules[0] = {
    left: '{{ msg.text }}',
    op: 'contains',
    right: 'x',
  };
  const field = 'cases.0.rules.0.left';
  const dropped = types.fitCondition(
    ports.addReference(base, 'cond', field, 'msg.is_group'),
    'cond',
    field,
  );
  assert.deepEqual(dropped.nodes[1].config.cases[0].rules[0], {
    left: '{{ msg.is_group }}',
    op: 'is_true',
    right: '',
  });
});

test('constants with one name are one variable with a line from each', () => {
  const base = greeting();
  assert.deepEqual(
    ports
      .dataLinks(base)
      .filter((link) => link.target === 'reply')
      .map((link) => [link.source, link.key])
      .sort(),
    [
      ['set_1', 'memory.run.called'],
      ['set_2', 'memory.run.called'],
    ],
  );
  // Side by side they share a name; on one path they do not.
  const add = (graph, from, branch) =>
    flow.addStep(graph, 'set', 'x', { x: 0, y: 0 }, { from, branch });
  const bare = greeting();
  bare.nodes = bare.nodes.filter((node) => node.id !== 'set_2');
  bare.edges = bare.edges.filter(
    (edge) => edge.to !== 'set_2' && edge.from !== 'set_2',
  );
  const beside = add(bare, 'cond', 'else');
  assert.equal(flow.constantName(beside.graph, beside.id, 'called'), 'called');
  const after = add(bare, 'set_1');
  assert.equal(flow.constantName(after.graph, after.id, 'called'), 'called2');
});

test('a copied step stands beside the original, unconnected', () => {
  const base = greeting();
  const copy = flow.duplicateStep(base, 'set_1', 320);
  const made = flow.stepById(copy.graph, copy.id);
  assert.deepEqual(made.config, base.nodes[2].config);
  assert.notEqual(made.config.items, base.nodes[2].config.items);
  assert.equal(copy.graph.edges, base.edges);
  assert.deepEqual(made.position, { x: 320, y: 0 });
  assert.notEqual(flow.duplicateStep(copy.graph, 'set_1', 320).id, copy.id);
  assert.equal(flow.duplicateStep(base, 'msg', 320), null);
  assert.equal(
    flow.isolateStep(base, 'set_1').edges.length,
    base.edges.length - 2,
  );
});

test('names work in every language of the interface', () => {
  for (const name of ['称呼', 'имя', 'ชื่อ', 'noidung', 'name_2']) {
    assert.equal(template.cleanName(name), name);
    assert.equal(
      template.singleRef(`{{ memory.run.${name} }}`),
      `memory.run.${name}`,
    );
    assert.deepEqual(ports.usedPaths(`{{ memory.run.${name} }}`), [
      `memory.run.${name}`,
    ]);
  }
  assert.equal(template.cleanName('2 a-b.c'), 'abc');
  assert.equal(template.singleRef('a {{ msg.text }}'), null);
});
