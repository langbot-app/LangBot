import assert from 'node:assert/strict';
import test from 'node:test';
import {
  applyBatchModels,
  batchModelTargets,
} from '../../src/app/home/workflows/lib/batch-models.ts';

const graph = {
  nodes: [
    {
      id: 'a',
      type: 'llm',
      name: 'A',
      config: { model_uuid: 'old', reasoning: 'high' },
    },
    { id: 'b', type: 'classify', name: 'B', config: {} },
    { id: 'c', type: 'tts', name: 'C', config: { model_uuid: 'voice' } },
    { id: 'd', type: 'agent', name: 'D', config: { model_uuid: 'agent' } },
  ],
  edges: [{ from: 'a', to: 'b' }],
};

test('batch change updates only selected kinds in one immutable graph', () => {
  const models = { llm: 'new', tts: 'voice2' };
  assert.deepEqual(
    batchModelTargets(graph, models, 'all').map((s) => s.id),
    ['a', 'b', 'c'],
  );
  const next = applyBatchModels(graph, models, 'all');
  assert.equal(next.nodes[0].config.model_uuid, 'new');
  assert.equal(next.nodes[0].config.reasoning, undefined);
  assert.equal(next.nodes[2].config.model_uuid, 'voice2');
  assert.equal(next.nodes[3], graph.nodes[3]);
  assert.equal(graph.nodes[0].config.model_uuid, 'old');
  assert.equal(next.edges, graph.edges);
});

test('empty-only, unchanged selection, and no selection preserve existing nodes', () => {
  const next = applyBatchModels(graph, { llm: 'new' }, 'empty');
  assert.equal(next.nodes[0], graph.nodes[0]);
  assert.equal(next.nodes[1].config.model_uuid, 'new');
  assert.equal(applyBatchModels(graph, {}, 'all'), graph);
  assert.equal(applyBatchModels(graph, { tts: 'voice' }, 'all'), graph);
});
