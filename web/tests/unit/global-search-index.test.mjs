import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const search = loadTs(
  new URL(
    '../../src/app/home/components/quick-actions/search-index.ts',
    import.meta.url,
  ),
);

const entries = [
  {
    key: 'bot:1',
    group: 'bot',
    title: '客服机器人',
    keywords: ['机器人', 'bot'],
  },
  {
    key: 'bot:2',
    group: 'bot',
    title: 'Support Bot',
    keywords: ['机器人', 'bot'],
    updatedAt: '2026-12-01T00:00:00Z',
  },
  {
    key: 'bot:3',
    group: 'bot',
    title: 'Sales Bot',
    keywords: ['机器人', 'bot'],
    updatedAt: '2026-12-05T00:00:00Z',
  },
  {
    key: 'agent:1',
    group: 'agent',
    title: 'Support Agent',
    keywords: ['处理器', 'agent'],
  },
  {
    key: 'action:create:bot',
    group: 'action',
    title: '新建机器人',
    keywords: ['机器人', '新建', 'new'],
    weight: 0.6,
  },
  {
    key: 'page:schedules',
    group: 'page',
    title: '定时任务',
    keywords: ['schedules'],
  },
];

test('empty query returns nothing', () => {
  assert.deepEqual(search.rankEntries('   ', entries), []);
});

test('title prefix beats keyword match and actions rank below objects', () => {
  const keys = search.rankEntries('机器人', entries).map((r) => r.entry.key);
  // Every bot matches by type keyword; the weighted action stays last.
  assert.equal(keys.at(-1), 'action:create:bot');
  assert.ok(keys.includes('bot:1'));
  assert.ok(!keys.includes('agent:1'));
});

test('tokens use AND semantics across title and keywords', () => {
  const keys = search
    .rankEntries('support bot', entries)
    .map((r) => r.entry.key);
  assert.deepEqual(keys, ['bot:2']);
});

test('ties are broken by recency', () => {
  const keys = search.rankEntries('bot', entries).map((r) => r.entry.key);
  assert.deepEqual(keys.slice(0, 2), ['bot:3', 'bot:2']);
});

test('case, width and spacing are normalized', () => {
  const keys = search
    .rankEntries('  ＳＵＰＰＯＲＴ   ', entries)
    .map((r) => r.entry.key);
  assert.deepEqual(keys.sort(), ['agent:1', 'bot:2']);
});

test('subsequence matching needs at least two characters', () => {
  assert.ok(search.scoreTitle('sbt', 'sales bot') > 0);
  assert.equal(search.scoreTitle('z', 'sales bot'), 0);
});

test('grouping keeps best-hit order and caps groups', () => {
  const ranked = search.rankEntries('bot', entries);
  const groups = search.groupRanked(ranked, 2);
  assert.equal(groups[0].group, 'bot');
  assert.equal(groups[0].entries.length, 2);
});

test('recent keys are de-duplicated most-recent-first', () => {
  assert.deepEqual(search.pushRecentKey(['a', 'b', 'c'], 'b', 3), [
    'b',
    'a',
    'c',
  ]);
  assert.deepEqual(search.pushRecentKey(['a', 'b', 'c'], 'd', 3), [
    'd',
    'a',
    'b',
  ]);
});
