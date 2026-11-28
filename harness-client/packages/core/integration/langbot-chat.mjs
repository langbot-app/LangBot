// Invoked with LangBot's test_harness_client.py fixture environment.
import assert from 'node:assert/strict';
import { createWebSocketSecureSocketFactory, ReconnectingHarnessTransport } from '../dist/transport.js';
import { ChatSession } from '../dist/chat-session.js';

const { url, clientX, clientEd, serverX, serverEd, token } = JSON.parse(process.env.HARNESS_TEST_FIXTURE);
const bytes = (value) => Buffer.from(value, 'base64');
const factory = createWebSocketSecureSocketFactory(url, {
  clientStaticKey: await crypto.subtle.importKey('pkcs8', bytes(clientX), 'X25519', false, ['deriveBits']),
  clientSigningKey: await crypto.subtle.importKey('pkcs8', bytes(clientEd), 'Ed25519', false, ['sign']),
  serverStaticKey: await crypto.subtle.importKey('raw', bytes(serverX), 'X25519', false, []),
  serverSigningKey: await crypto.subtle.importKey('raw', bytes(serverEd), 'Ed25519', false, ['verify']),
  expectedKid: 'server-kid', timeoutMs: 4000,
}, (endpoint) => new WebSocket(endpoint, { headers: { Origin: 'http://127.0.0.1' } }));

function makeTransport(accountUuid) {
  const selection = { instanceId: 'instance', workspaceUuid: 'workspace', accountUuid,
    processorUuid: 'agent', processorKind: 'agent' };
  let onDisconnect;
  const transport = new ReconnectingHarnessTransport(selection, async () => {
    const { socket, channel } = await factory();
    return { channel, socket: {
      send: (frame) => socket.send(frame), close: () => socket.close(), onFrame: (fn) => socket.onFrame(fn),
      onClose: (fn) => socket.onClose(() => { fn(); onDisconnect?.(); }),
    } };
  }, async () => token, 3000);
  const messages = [];
  let chatSession;
  let resolveReply;
  return {
    transport,
    onDisconnect: (fn) => { onDisconnect = fn; },
    selection,
    async request(id) {
      const { promise, resolve } = Promise.withResolvers();
      resolveReply = resolve;
      if (!chatSession) {
        const history = { append: async (_scope, message) => { messages.push(message); return true; } };
        const conversation = { id: 'thread-1', ...selection, createdAt: 1, updatedAt: 1 };
        chatSession = new ChatSession(conversation, history, transport, (message) => resolveReply?.(message),
          (error) => { throw error; });
      }
      await chatSession.send('ping', id);
      let timer;
      const timeout = new Promise((_, reject) => {
        timer = setTimeout(() => reject(Error('Missing associated chat reply')), 3000);
      });
      const reply = await Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
      assert.equal(reply.content, 'pong');
      assert.equal(reply.inReplyTo, id);
      assert.ok(reply.id);
      assert.ok(messages.some((message) => message.id === reply.id));
      return reply;
    },
    close() { chatSession?.close(); transport.close(); },
  };
}

// LangBot's fixture checks five authorization lookups, two dispatches, and
// distinct connection IDs for the first and second successful messages.
const allowed = makeTransport('account');
const denied = makeTransport('different-account');
try {
  const firstClosed = Promise.withResolvers();
  allowed.onDisconnect(firstClosed.resolve);
  assert.equal((await allowed.request('first')).content, 'pong');
  await firstClosed.promise;
  assert.equal((await allowed.request('second')).content, 'pong');
  await assert.rejects(denied.transport.send(denied.selection, 'thread-1', 'denied', 'ping'), /chat_authentication_rejected/);
} finally {
  allowed.close();
  denied.close();
}
