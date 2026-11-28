import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import {
  conversationScopeKey,
  makeMessageRequest,
  MemoryConversationRepository,
  ProcessorSessionState,
} from '../dist/conversations.js';
const vectors = JSON.parse(await readFile(new URL('./protocol-vectors.json', import.meta.url), 'utf8'));

const selection = (accountUuid, processorUuid) => ({
  instanceId: 'instance-1', accountUuid, workspaceUuid: 'workspace-1',
  processorUuid, processorKind: 'agent',
});

test('cross-end scope and message-request protocol vectors', async () => {
  // Shared vector contract for LangBot adapter/tests and the TypeScript client.
  const scope = vectors.conversation_scope;
  assert.equal(conversationScopeKey({ instanceId: scope.instance_id, accountUuid: scope.account_uuid,
    workspaceUuid: scope.workspace_uuid, processorUuid: scope.processor_uuid }), scope.storage_key);
  const request = vectors.message_request;
  assert.deepEqual(makeMessageRequest(request.selection, request.conversation_id, request.message_id, request.content), request.expected);
});

test('conversation and messages are isolated by account and processor', async () => {
  const repo = new MemoryConversationRepository();
  const a = selection('account-A', 'processor-7');
  const b = selection('account-A', 'processor-8');
  const c = selection('account-B', 'processor-7');
  await repo.put({ id: 'conv-A', ...a, createdAt: 1, updatedAt: 1 });
  await repo.put({ id: 'conv-B', ...b, createdAt: 2, updatedAt: 2 });
  await repo.put({ id: 'conv-C', ...c, createdAt: 3, updatedAt: 3 });

  await repo.addMessage({ id: 'm1', conversationId: 'conv-A', ...a, role: 'user', content: 'hello', createdAt: 4 });
  await repo.addMessage({ id: 'm2', conversationId: 'conv-A', ...a, role: 'assistant', content: 'hi', createdAt: 5, inReplyTo: 'm1', final: true });
  await repo.addMessage({ id: 'm1', conversationId: 'conv-A', ...a, role: 'user', content: 'retry', createdAt: 6 });

  assert.deepEqual((await repo.list(a)).map((item) => item.id), ['conv-A']);
  assert.deepEqual((await repo.list(b)).map((item) => item.id), ['conv-B']);
  assert.deepEqual((await repo.list(c)).map((item) => item.id), ['conv-C']);
  assert.deepEqual((await repo.listMessages('conv-A')).map(({ id, inReplyTo }) => [id, inReplyTo]), [['m1', undefined], ['m2', 'm1']]);
  await assert.rejects(repo.addMessage({ id: 'cross', conversationId: 'conv-A', ...b, role: 'user', content: 'wrong scope', createdAt: 7 }), /conversation_scope_mismatch/);
});

test('processor selection state is scoped to instance, account, and workspace', () => {
  const state = new ProcessorSessionState();
  const first = { ...selection('account-A', 'processor-7'), workspaceUuid: 'workspace-1' };
  const second = { ...selection('account-A', 'processor-8'), workspaceUuid: 'workspace-2' };
  state.select(first);
  state.select(second);
  assert.equal(state.current('instance-1', 'account-A', 'workspace-1').processorUuid, 'processor-7');
  assert.equal(state.current('instance-1', 'account-A', 'workspace-2').processorUuid, 'processor-8');
  assert.equal(state.current('instance-1', 'account-B', 'workspace-1'), undefined);
  state.clearAccount('instance-1', 'account-A');
  assert.equal(state.current('instance-1', 'account-A', 'workspace-1'), undefined);
});
