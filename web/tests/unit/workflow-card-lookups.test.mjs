import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';
const { indexCardLinks, indexCardIssues } = loadTs(
  new URL('../../src/app/home/workflows/lib/cardLookups.ts', import.meta.url),
);

test('card lookups preserve link order, distinct input nets and two-way adjacency', () => {
  const link = (source, key, target, field) => ({ source, key, target, field });
  const links = [
    link('b', 'k', 'a', 'f'),
    link('a', 'k', 'c', 'g'),
    link('c', 'j', 'a', 'f'),
    link('b', 'k', 'a', 'f'),
    link('b', 'k', 'a', 'g'),
    link('a', 'x', 'a', 'f'),
  ];
  for (const snapshot of [links, links.slice(1, 3), [], [...links]]) {
    const indexed = indexCardLinks(snapshot);
    for (const id of ['a', 'b', 'c', 'missing']) {
      const row = indexed.get(id);
      assert.deepEqual(
        row?.outgoing ?? [],
        snapshot.filter((l) => l.source === id),
      );
      for (const field of ['f', 'g', 'absent']) {
        const incoming = snapshot.filter(
          (l) => l.target === id && l.field === field,
        );
        assert.deepEqual(
          [...(row?.inputs.get(field) ?? [])],
          [...new Set(incoming.map((l) => l.source + ':' + l.key))],
        );
      }
      for (const focused of ['a', 'b', 'c', 'missing'])
        assert.equal(
          row?.neighbors.has(focused) ?? false,
          snapshot.some(
            (l) =>
              (l.source === id && l.target === focused) ||
              (l.target === id && l.source === focused),
          ),
        );
    }
  }
});

test('validation snapshots preserve severity and order within a card, excluding global issues', () => {
  const issues = [
    { code: 'warn', severity: 'warning', node_id: 'a' },
    { code: 'global', severity: 'error' },
    { code: 'other', severity: 'error', node_id: 'b' },
    { code: 'one', severity: 'error', node_id: 'a' },
    { code: 'two', severity: 'error', node_id: 'a' },
  ];
  for (const snapshot of [issues, issues.slice(0, 1), []]) {
    const indexed = indexCardIssues(snapshot);
    assert.equal(indexed.has(undefined), false);
    for (const id of ['a', 'b', 'missing'])
      for (const severity of ['error', 'warning'])
        assert.deepEqual(
          indexed.get(id)?.[severity] ?? [],
          snapshot.filter((i) => i.node_id === id && i.severity === severity),
        );
  }
});

test('indexed outputs retain hidden counts and used extension keys after replacement', () => {
  const icons = new Proxy({}, { get: () => null, has: () => true });
  const { visibleOutputs } = loadTs(
    new URL('../../src/app/home/workflows/lib/ports.ts', import.meta.url),
    { 'lucide-react': icons },
  );
  const make = (id, type, config) => ({ id, type, name: id, config });
  const nodes = [
    make('s', 'start', { type: 'message' }),
    make('r', 'reply', { text: '' }),
    make('h', 'http', { method: 'GET', url: '' }),
  ];
  const graph = { nodes, edges: [] };
  const link = (source, key, target) => ({
    source,
    key,
    target,
    field: 'text',
  });
  const orig = [
    link('s', 'sender_name', 'r'),
    link('r', 'extra.b', 'h'),
    link('r', 'extra.a', 's'),
    link('r', 'extra.b', 's'),
    link('h', 'json', 's'),
  ];
  for (const links of [orig, orig.slice(3), [], [...orig]]) {
    const index = indexCardLinks(links);
    for (const node of nodes)
      for (const expanded of [false, true])
        assert.deepEqual(
          visibleOutputs(
            graph,
            node,
            expanded,
            index.get(node.id)?.outgoing ?? [],
          ),
          visibleOutputs(graph, node, expanded, links),
        );
  }
});
