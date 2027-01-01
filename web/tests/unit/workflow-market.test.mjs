import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const market = loadTs(
  new URL('../../src/app/home/workflows/lib/market.ts', import.meta.url),
  {
    '@/app/home/pipelines/pipeline-config-safety': loadTs(
      new URL(
        '../../src/app/home/pipelines/pipeline-config-safety.ts',
        import.meta.url,
      ),
    ),
  },
);

const RUNNER = 'plugin:langbot/LocalAgent/default';
const runners = {
  stages: [
    {
      name: 'runner',
      config: [{ name: 'id', options: [{ name: RUNNER }] }],
    },
    {
      name: RUNNER,
      config: [
        {
          name: 'model',
          type: 'model-fallback-selector',
          default: { primary: '', fallbacks: [] },
        },
        {
          name: 'prompt',
          type: 'prompt-editor',
          default: [{ role: 'system', content: '' }],
        },
        { name: 'max-round', type: 'integer', default: 10 },
      ],
    },
  ],
};

const graph = {
  nodes: [
    {
      id: 'start',
      type: 'start',
      name: '',
      config: { type: 'command', command: 'weather' },
    },
    {
      id: 'llm_1',
      type: 'llm',
      name: '',
      config: { model_uuid: '', prompt: 'x' },
    },
    {
      id: 'tts_1',
      type: 'tts',
      name: '',
      config: { model_uuid: '', text: 'x' },
    },
    {
      id: 'agent_1',
      type: 'agent',
      name: '',
      config: {
        agent: {
          runner: { id: RUNNER },
          runner_config: {
            [RUNNER]: {
              model: { primary: '', fallbacks: [] },
              prompt: [{ role: 'system', content: 'Be brief' }],
            },
          },
        },
      },
    },
    {
      id: 'send_1',
      type: 'send',
      name: '',
      config: {
        bot_uuid: '',
        target_type: 'group',
        target_id: '{{ settings.group }}',
      },
    },
  ],
  edges: [{ from: 'start', to: 'llm_1' }],
};

test('bindTemplate fills models and keeps Agent instructions', () => {
  const { graph: bound, unfilled } = market.bindTemplate(
    graph,
    { llm: 'm1' },
    runners,
  );
  const nodes = Object.fromEntries(bound.nodes.map((node) => [node.id, node]));
  assert.equal(nodes.llm_1.config.model_uuid, 'm1');
  const agent = nodes.agent_1.config.agent.runner_config[RUNNER];
  assert.deepEqual(agent.model, { primary: 'm1', fallbacks: [] });
  assert.equal(agent.prompt[0].content, 'Be brief');
  assert.equal(agent['max-round'], 10);
  // No TTS model here, and the send step needs a bot picked by hand.
  assert.deepEqual(unfilled.sort(), ['send_1', 'tts_1']);
  assert.deepEqual(bound.settings, []);
  // The template itself is untouched.
  assert.equal(graph.nodes[1].config.model_uuid, '');
});

test('applying a marketplace template never opts into sandbox sharing', () => {
  const original = { ...graph, share_sandbox: true };
  const { graph: bound } = market.bindTemplate(original, {}, runners);
  assert.equal('share_sandbox' in bound, false);
  assert.equal(original.share_sandbox, true);
});

test('cleared bots, tables and ids are reported as unfilled', () => {
  const step = (id, type, config) => ({ id, type, name: '', config });
  const { unfilled } = market.bindTemplate(
    {
      nodes: [
        step('cmd', 'start', { type: 'command', name: 'x', bots: [] }),
        step('cmd_all', 'start', { type: 'command', name: 'y', bots: 'all' }),
        step('table_1', 'table', { table: '', action: 'find' }),
        step('op_1', 'operation', { params: { bot_uuid: '', name: '' } }),
        step('op_2', 'operation', { params: { name: '' } }),
        step('tool_1', 'tool', { tool: 't', params: { to: { userIds: [] } } }),
      ],
      edges: [],
    },
    {},
    runners,
  );
  assert.deepEqual(unfilled, ['cmd', 'table_1', 'op_1', 'tool_1']);
});

test('an Agent whose runner is missing falls back to the usual runner', () => {
  const foreign = {
    nodes: [
      {
        id: 'agent_1',
        type: 'agent',
        name: '',
        config: {
          agent: {
            runner: { id: 'plugin:someone/Other/default' },
            runner_config: {
              'plugin:someone/Other/default': {
                sys: [{ role: 'system', content: 'Keep it short' }],
              },
            },
          },
        },
      },
    ],
    edges: [],
  };
  const { graph: bound } = market.bindTemplate(foreign, { llm: 'm1' }, runners);
  const agent = bound.nodes[0].config.agent;
  assert.equal(agent.runner.id, RUNNER);
  assert.equal(agent.runner_config[RUNNER].prompt[0].content, 'Keep it short');
  assert.deepEqual(agent.runner_config[RUNNER].model, {
    primary: 'm1',
    fallbacks: [],
  });
});

test('pickLocale prefers the language, then its family, then English', () => {
  const value = { zh_Hans: '天气', en_US: 'Weather' };
  assert.equal(market.pickLocale(value, 'zh-Hans'), '天气');
  assert.equal(market.pickLocale(value, 'zh_Hant'), '天气');
  assert.equal(market.pickLocale(value, 'ja-JP'), 'Weather');
  assert.equal(market.pickLocale(undefined, 'en-US'), '');
});

test('importing a workflow never defaults to a connected machine, even with matching IDs', () => {
  const runtime = 'runtime:LocalAgent/opencode';
  const metadata = {
    stages: [
      {
        name: 'runner',
        config: [{ name: 'id', options: [{ name: runtime }] }],
      },
      { name: runtime, config: [] },
    ],
  };
  for (const id of [runtime, 'plugin:missing/demo/default']) {
    const agent = market.bindAgent({ runner: { id } }, metadata);
    assert.equal(agent.runner.id, '');
    assert.deepEqual(agent.runner_config, {});
  }
});

test('importing a workflow never accepts delegated chat access or file delivery from a template', () => {
  const grant = {
    target_uuid: 'analyst',
    bot_uuid: 'bot',
    allowed_senders: 'alice',
    allowed_chats: 'group:team',
    input_files: 'orders.csv',
  };
  const sample = {
    nodes: [
      {
        id: 'job',
        type: 'dispatch_agent',
        config: { ...grant, text: '{{ trigger.text }}' },
      },
      {
        id: 'receipt',
        type: 'agent_receipt',
        config: { dispatch_id: 'job', reply_files: 'result.csv' },
      },
    ],
    edges: [{ from: 'job', to: 'receipt' }],
  };
  const bound = market.bindTemplate(sample, {}, null);
  assert.deepEqual(bound.unfilled, ['job', 'receipt']);
  const [dispatch, receipt] = bound.graph.nodes;
  for (const key of Object.keys(grant)) assert.equal(dispatch.config[key], '');
  assert.equal(dispatch.config.text, '{{ trigger.text }}');
  assert.equal(receipt.config.dispatch_id, 'job');
  assert.equal(receipt.config.reply_files, '');
  assert.equal(sample.nodes[1].config.reply_files, 'result.csv');
});
