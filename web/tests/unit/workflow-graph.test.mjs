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
const { routeWires, roundedPath } = load('route');
const { layout, normalize, withPositions, NODE_WIDTH } = load('layout');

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

test('loading and laying out saved graphs preserve the sharing choice and keep old graphs unchanged', () => {
  assert.equal('share_sandbox' in normalize(graph()), false);
  for (const share_sandbox of [true, false]) {
    const copy = structuredClone({ ...graph(), share_sandbox });
    assert.equal(layout(normalize(copy)).share_sandbox, share_sandbox);
  }
});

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

test('layout does not shift a large merge subtree over a sibling branch', () => {
  const nodes = [
    start('left', { type: 'message' }),
    start('right', { type: 'message' }),
    ...Array.from({ length: 13 }, (_, index) =>
      step(`merge-${index}`, 'reply', { text: 'x' }),
    ),
    step('sibling', 'reply', { text: 'x' }),
  ];
  const edges = [
    { from: 'left', to: 'merge-0' },
    { from: 'right', to: 'merge-0' },
    { from: 'left', to: 'sibling' },
    ...Array.from({ length: 12 }, (_, index) => ({
      from: `merge-${index}`,
      to: `merge-${index + 1}`,
    })),
  ];
  const placed = layout({ nodes, edges });
  const x = Object.fromEntries(
    placed.nodes.map((node) => [node.id, node.position.x]),
  );
  assert.ok(
    Math.abs(x['merge-0'] - x.sibling) >= NODE_WIDTH,
    'the merge subtree must remain clear of the sibling branch',
  );
});

test('layout still centers a large merge when its subtree has clear space', () => {
  const nodes = [
    start('left', { type: 'message' }),
    start('right', { type: 'message' }),
    ...Array.from({ length: 13 }, (_, index) =>
      step(`merge-${index}`, 'reply', { text: 'x' }),
    ),
  ];
  const edges = [
    { from: 'left', to: 'merge-0' },
    { from: 'right', to: 'merge-0' },
    ...Array.from({ length: 12 }, (_, index) => ({
      from: `merge-${index}`,
      to: `merge-${index + 1}`,
    })),
  ];
  const placed = layout({ nodes, edges });
  const x = Object.fromEntries(
    placed.nodes.map((node) => [node.id, node.position.x]),
  );
  assert.equal(
    x['merge-0'] + NODE_WIDTH / 2,
    (x.left + x.right + NODE_WIDTH) / 2,
  );
});

test('layout keeps clear gutters between nodes in large workflows', () => {
  const nodes = [
    start('root', { type: 'message' }),
    ...Array.from({ length: 39 }, (_, index) =>
      step(`branch-${index}`, 'reply', { text: 'x' }),
    ),
  ];
  const edges = nodes.slice(1).map((node) => ({ from: 'root', to: node.id }));
  const placed = layout({ nodes, edges });
  const xs = placed.nodes
    .slice(1)
    .map((node) => node.position.x)
    .sort((left, right) => left - right);
  assert.ok(xs.length >= 2);
  assert.equal(xs[1] - xs[0], NODE_WIDTH + 56);
});

test('layout groups first-level branch regions without extra whitespace', () => {
  const nodes = [
    start('root', { type: 'message' }),
    step('left', 'reply', { text: 'left' }),
    step('right', 'reply', { text: 'right' }),
  ];
  const placed = layout({
    nodes,
    edges: [
      { from: 'root', to: 'left', branch: 'left' },
      { from: 'root', to: 'right', branch: 'right' },
    ],
  });
  const xs = placed.nodes
    .slice(1)
    .map((node) => node.position.x)
    .sort((left, right) => left - right);
  assert.equal(xs[1] - xs[0], NODE_WIDTH + 56);
});

test('layout keeps nested branch groups contiguous without widening their gaps', () => {
  const nodes = [
    start('root', { type: 'message' }),
    step('left', 'reply', { text: 'left' }),
    step('right', 'reply', { text: 'right' }),
    step('left-a', 'reply', { text: 'left a' }),
    step('right-a', 'reply', { text: 'right a' }),
    step('left-b', 'reply', { text: 'left b' }),
    step('right-b', 'reply', { text: 'right b' }),
  ];
  const placed = layout({
    nodes,
    edges: [
      { from: 'root', to: 'left' },
      { from: 'root', to: 'right' },
      { from: 'left', to: 'left-a' },
      { from: 'left', to: 'left-b' },
      { from: 'right', to: 'right-a' },
      { from: 'right', to: 'right-b' },
    ],
  });
  const x = Object.fromEntries(
    placed.nodes.map((node) => [node.id, node.position.x]),
  );
  assert.equal(Math.abs(x['left-a'] - x['left-b']), NODE_WIDTH + 56);
  assert.equal(Math.abs(x['right-a'] - x['right-b']), NODE_WIDTH + 56);
  assert.ok(
    Math.max(x['left-a'], x['left-b']) < Math.min(x['right-a'], x['right-b']),
  );
});

/** Cards of a column, and a wire between two of them. */
const column = (tops, x = 0, height = 120) =>
  tops.map((top) => ({ left: x, right: x + 264, top, bottom: top + height }));
const wire = (id, net, from, y, to, targetY) => ({
  id,
  net,
  source: { x: from.right, y },
  target: { x: to.left, y: targetY },
  targetTop: to.top,
});

/** Lines stay off the cards and apart; returns how often they cross. */
function checkRoutes(wires, cards) {
  const routes = routeWires(wires, cards);
  const segments = wires.flatMap((item) => {
    const { points } = routes.get(item.id);
    assert.deepEqual(points[0], item.source);
    assert.equal(points.at(-1).x, item.target.x);
    assert.ok(Math.abs(points.at(-1).y - item.target.y) <= 4);
    return points.slice(1).map((b, i) => ({
      net: item.net,
      a: points[i],
      b,
      // Variables of one field meet at its port.
      end: i === points.length - 2,
    }));
  });
  for (const { a, b } of segments)
    for (const card of cards)
      assert.ok(
        Math.max(a.x, b.x) <= card.left ||
          Math.min(a.x, b.x) >= card.right ||
          Math.max(a.y, b.y) <= card.top ||
          Math.min(a.y, b.y) >= card.bottom,
        `a line crosses the card at ${card.left},${card.top}`,
      );
  let crossings = 0;
  for (const [index, one] of segments.entries())
    for (const two of segments.slice(index + 1)) {
      if (one.net === two.net || (one.end && two.end)) continue;
      const flat = (s) => s.a.y === s.b.y;
      const range = (s, axis) => [
        Math.min(s.a[axis], s.b[axis]),
        Math.max(s.a[axis], s.b[axis]),
      ];
      if (flat(one) === flat(two)) {
        const [across, along] = flat(one) ? ['y', 'x'] : ['x', 'y'];
        const [from, to] = range(one, along);
        const [start, end] = range(two, along);
        if (Math.min(to, end) > Math.max(from, start))
          assert.ok(
            Math.abs(one.a[across] - two.a[across]) >= 5,
            `${one.net} and ${two.net} share a stretch`,
          );
        continue;
      }
      const [h, v] = flat(one) ? [one, two] : [two, one];
      const [left, right] = range(h, 'x');
      const [top, bottom] = range(v, 'y');
      if (v.a.x > left && v.a.x < right && h.a.y > top && h.a.y < bottom)
        crossings += 1;
    }
  return { routes, crossings };
}

test('variables never share a stretch and go around the cards', () => {
  const cards = column([0, 200, 400, 600]);
  const [first, second, third, last] = cards;
  const { routes, crossings } = checkRoutes(
    [
      wire('a', 'text', first, 60, second, 270),
      wire('b', 'text', first, 60, third, 470),
      wire('c', 'body', second, 300, third, 470),
      wire('d', 'reply', third, 500, last, 670),
    ],
    cards,
  );
  assert.equal(crossings, 0);
  // Both uses of one variable leave by the same trunk and split at a dot.
  assert.equal(routes.get('a').points[1].x, routes.get('b').points[1].x);
  assert.deepEqual(routes.get('b').joints, [routes.get('a').points[2]]);
  assert.notEqual(routes.get('b').points[1].x, routes.get('c').points[1].x);
  assert.match(roundedPath(routes.get('a').points), /^M264,60 L.* L0,270$/);
});

test('several variables into several fields of one card stay apart', () => {
  const cards = column([0, 200]);
  const [from, to] = cards;
  const { crossings } = checkRoutes(
    [
      wire('a', 'one', from, 40, to, 250),
      wire('b', 'two', from, 64, to, 250),
      wire('c', 'three', from, 88, to, 274),
      wire('d', 'one', from, 40, to, 298),
    ],
    cards,
  );
  assert.ok(crossings <= 3, `${crossings} crossings`);
});

test('neighbouring columns keep their lines apart', () => {
  const left = column([0, 200, 400]);
  const right = column([200, 400], 320);
  checkRoutes(
    [
      wire('a', 'one', left[0], 40, left[1], 250),
      wire('b', 'one', left[0], 40, right[0], 250),
      wire('c', 'two', left[1], 300, left[2], 450),
      wire('d', 'three', right[0], 300, right[1], 450),
      wire('e', 'two', left[1], 300, right[1], 474),
    ],
    [...left, ...right],
  );
});

test('a blocked trunk makes a detour between two rows', () => {
  const [below, last] = column([200, 400], 120);
  const [from] = column([0], -60);
  const beside = { left: 330, right: 594, top: 0, bottom: 120 };
  const { routes } = checkRoutes(
    [wire('a', 'x', from, 60, below, 260), wire('b', 'x', from, 60, last, 460)],
    [from, beside, below, last],
  );
  assert.ok(routes.get('b').points.length > 6);
});

test('a card beside the column is passed on its far side', () => {
  const cards = column([0, 400]);
  const beside = { left: 250, right: 514, top: 200, bottom: 320 };
  const { routes } = checkRoutes(
    [wire('a', 'x', cards[0], 60, cards[1], 460)],
    [...cards, beside],
  );
  assert.ok(routes.get('a').points[1].x > beside.right);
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
