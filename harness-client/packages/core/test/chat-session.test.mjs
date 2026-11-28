import assert from 'node:assert/strict';
import { test } from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { ChatSession } from '../dist/chat-session.js';

const conversation = {
  id: 'thread-1', instanceId: 'instance', accountUuid: 'account', workspaceUuid: 'workspace',
  processorUuid: 'agent', processorKind: 'agent', createdAt: 1, updatedAt: 1,
};

function harness(send = async () => {}, timeoutMs) {
  const messages = [];
  const history = {
    async append(scope, message) {
      assert.equal(scope.id, conversation.id);
      if (message.inReplyTo) assert.ok(messages.some((row) => row.id === message.inReplyTo && row.role === 'user'));
      messages.push(message);
      return true;
    },
  };
  const listeners = new Set();
  let disconnects = 0;
  const transport = {
    async send(...args) { return send(...args); },
    onMessage(listener) { listeners.add(listener); return () => listeners.delete(listener); },
    close() {}, disconnect() { disconnects += 1; },
    receive(frame) { for (const listener of listeners) listener(frame); },
  };
  const received = [];
  const { promise: error, resolve: onError } = Promise.withResolvers();
  const session = new ChatSession(conversation, history, transport, (message) => received.push(message), onError, timeoutMs);
  return { messages, received, session, transport, error, disconnects: () => disconnects };
}

test('associates current LangBot adapter reply with the only pending user message', async () => {
  const app = harness();
  await app.session.send('hello', 'user-1');
  app.transport.receive({ type: 'message', role: 'assistant', content: 'pong', final: true,
    conversation_id: conversation.id, processor_uuid: conversation.processorUuid });
  await setImmediate();
  assert.equal(app.messages.length, 2);
  assert.equal(app.messages[1].role, 'assistant');
  assert.equal(app.messages[1].inReplyTo, 'user-1');
  assert.equal(typeof app.messages[1].id, 'string');
  assert.equal(app.messages[1].content, 'pong');
  assert.equal(app.received.length, 1);
  assert.equal(app.disconnects(), 1);
});

test('does not send a second turn on a connection waiting for an uncorrelated reply', async () => {
  const app = harness(async () => {});
  await app.session.send('first', 'user-1');
  try {
    await assert.rejects(app.session.send('second', 'user-2'), /chat_reply_pending/);
    assert.equal(app.messages.length, 1);
  } finally { app.session.close(); }
});

test('uses explicit reply association and rejects replies outside the active context', async () => {
  const app = harness();
  await app.session.send('hello', 'user-1');
  app.transport.receive({ type: 'message', role: 'assistant', content: 'wrong workspace', final: true,
    workspace_uuid: 'other', conversation_id: conversation.id, processor_uuid: conversation.processorUuid, in_reply_to: 'user-1' });
  app.transport.receive({ type: 'message', role: 'assistant', content: 'ok', final: true,
    workspace_uuid: conversation.workspaceUuid, conversation_id: conversation.id, processor_uuid: conversation.processorUuid,
    message_id: 'reply-1', in_reply_to: 'user-1' });
  assert.equal(app.messages.length, 2);
  assert.equal(app.messages[1].id, 'reply-1');
  assert.equal(app.messages[1].inReplyTo, 'user-1');
});

test('removes an unsent message from the reply-correlation queue', async () => {
  const app = harness(async () => { throw new Error('socket failed'); });
  await assert.rejects(app.session.send('hello', 'user-1'), /socket failed/);
  app.transport.receive({ type: 'message', role: 'assistant', content: 'late', final: true,
    conversation_id: conversation.id, processor_uuid: conversation.processorUuid });
  assert.equal(app.messages.length, 1);
  assert.equal(app.received.length, 0);
});

test('reply timeout retires the socket and allows another turn', async () => {
  const app = harness(undefined, 5);
  try {
    await app.session.send('first', 'user-1');
    assert.equal((await app.error).message, 'chat_reply_timeout');
    assert.equal(app.disconnects(), 1);
    await app.session.send('second', 'user-2');
    assert.equal(app.messages.length, 2);
  } finally { app.session.close(); }
});
