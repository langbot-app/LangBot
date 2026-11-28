import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import {
  acceptHs1,
  confirmationFor,
  createWebSocketSecureSocketFactory,
  makeHandshakeTranscript,
  ReconnectingHarnessTransport,
  SecureChannel,
  SequenceWindow,
  verifyConfirmation,
} from '../dist/transport.js';
import { conversationScopeKey } from '../dist/conversations.js';
import { makeMessageRequest } from '../dist/conversations.js';
import { derive } from '../dist/crypto/suite.js';
import { seal } from '../dist/crypto/suite.js';

const b64 = (bytes) => Buffer.from(bytes).toString('base64');
const vectors = JSON.parse(await readFile(new URL('./protocol-vectors.json', import.meta.url), 'utf8'));

test('server handshake signature transcript is unambiguous and binds the server nonce', () => {
  const hs1 = vectors.hts1_handshake.hs1;
  assert.equal(makeHandshakeTranscript(hs1), vectors.hts1_handshake.signed_transcript);
  assert.notEqual(makeHandshakeTranscript(hs1), makeHandshakeTranscript({ ...hs1, nonce_s: 'nonce-2' }));
});

test('encrypted WebSocket frame fields and processor routing agree with shared vectors', () => {
  const selection = vectors.message_request.selection;
  const keys = { clientToHost: new Uint8Array(32).fill(1), hostToClient: new Uint8Array(32).fill(2), confirmation: new Uint8Array(32) };
  const frame = new SecureChannel(keys, 'key-1').encode(makeMessageRequest(selection, 'conversation-9', 'message-3', 'hello'));
  assert.deepEqual(Object.keys(frame).sort(), Object.keys(vectors.encrypted_frame).sort());
  assert.equal(frame.seq, '0');
  assert.equal(frame.kind, 'ws');
  assert.equal(frame.v, 1);
  assert.equal(frame.kid, 'key-1');
  assert.equal(typeof frame.box, 'string');
});

test('confirmation mismatch and nonce replay are rejected', async () => {
  const key = new Uint8Array(32).fill(9);
  const nonceCache = new Set();
  const hs1 = { v: 1, kid: 'key-1', e_h: 'AQID', ts: 1700000000, nonce_s: 'nonce-1' };
  const ec = 'BAUG';
  const confirmation = Buffer.from(confirmationFor(key, hs1, ec)).toString('base64');
  assert.equal(await verifyConfirmation(key, hs1, ec, confirmation, nonceCache), true);
  await assert.rejects(verifyConfirmation(key, hs1, ec, 'wrong-confirmation', new Set()), /confirmation_mismatch/);
  await assert.rejects(verifyConfirmation(key, hs1, ec, confirmation, nonceCache), /nonce_replay/);
});

test('sequence window rejects replay and values outside its sliding range', () => {
  const window = new SequenceWindow(8);
  assert.equal(window.accept(0n), true);
  assert.equal(window.accept(0n), false);
  assert.equal(window.accept(8n), true);
  assert.equal(window.accept(0n), false);
  assert.equal(window.accept(1n), true);
  assert.equal(window.accept(0n), false);
  assert.equal(window.accept(-1n), false);
});

test('unauthenticated high sequence cannot poison the receive replay window', () => {
  const keys = { clientToHost: new Uint8Array(32).fill(1), hostToClient: new Uint8Array(32).fill(2), confirmation: new Uint8Array(32) };
  const channel = new SecureChannel(keys, 'kid');
  const forged = seal(keys.hostToClient, 9999n, new TextEncoder().encode('{"type":"forged"}'));
  forged[0] ^= 1;
  assert.throws(() => channel.decode({ v: 1, kid: 'kid', seq: '9999', kind: 'ws', box: b64(forged) }), /frame_authentication_failed/);
  const authentic = seal(keys.hostToClient, 0n, new TextEncoder().encode('{"type":"reply"}'));
  assert.deepEqual(channel.decode({ v: 1, kid: 'kid', seq: '0', kind: 'ws', box: b64(authentic) }), { type: 'reply' });
});

test('invalid pinned-server signature is rejected before deriving session keys', async () => {
  const serverSigning = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
  const serverStatic = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const clientStatic = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const clientSigning = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
  const hs1 = { v: 1, kid: 'key-1', e_h: b64(new Uint8Array(32)), ts: 1700000000, nonce_s: 'nonce-1', sig_h: 'AAAA' };
  await assert.rejects(acceptHs1(hs1, {
    serverSigningKey: serverSigning.publicKey,
    serverStaticKey: serverStatic.publicKey,
    clientStaticKey: clientStatic.privateKey,
    clientSigningKey: clientSigning.privateKey,
    nowSeconds: hs1.ts,
  }), /server_signature_mismatch/);
});

test('valid HS1 produces a verifiable HS2 signature and matching confirmation', async () => {
  const serverSigning = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
  const serverStatic = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const serverEphemeral = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const clientStatic = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const clientSigning = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
  const hs1 = {
    v: 1, kid: 'key-1', ts: 1700000000, nonce_s: 'fresh-server-nonce',
    e_h: b64(await crypto.subtle.exportKey('raw', serverEphemeral.publicKey)), sig_h: '',
  };
  hs1.sig_h = b64(await crypto.subtle.sign('Ed25519', serverSigning.privateKey,
    new TextEncoder().encode(makeHandshakeTranscript(hs1))));
  const result = await acceptHs1(hs1, {
    serverSigningKey: serverSigning.publicKey,
    serverStaticKey: serverStatic.publicKey,
    clientStaticKey: clientStatic.privateKey,
    clientSigningKey: clientSigning.privateKey,
    seenNonces: new Set(),
    nowSeconds: hs1.ts,
  });
  const ec = await crypto.subtle.importKey('raw', Buffer.from(result.response.e_c, 'base64'), { name: 'X25519' }, false, []);
  const dh1 = new Uint8Array(await crypto.subtle.deriveBits({ name: 'X25519', public: ec }, serverEphemeral.privateKey, 256));
  const clientStaticPublic = await crypto.subtle.importKey('raw', await crypto.subtle.exportKey('raw', clientStatic.publicKey), { name: 'X25519' }, false, []);
  const dh2 = new Uint8Array(await crypto.subtle.deriveBits({ name: 'X25519', public: ec }, serverStatic.privateKey, 256));
  const dh3 = new Uint8Array(await crypto.subtle.deriveBits({ name: 'X25519', public: clientStaticPublic }, serverEphemeral.privateKey, 256));
  const transcript = new TextEncoder().encode(`${makeHandshakeTranscript(hs1)}\n${result.response.e_c}`);
  const shared = derive(Buffer.concat([dh1, dh2, dh3]), hs1.kid, transcript);
  assert.deepEqual(Buffer.from(shared.clientToHost), Buffer.from(result.session.clientToHost));
  assert.deepEqual(Buffer.from(shared.confirmation), Buffer.from(result.session.confirmation));
  assert.equal(await crypto.subtle.verify('Ed25519', clientSigning.publicKey,
    Buffer.from(result.response.sig_c, 'base64'), Buffer.concat([Buffer.from('HTS1/HS2\n'), Buffer.from(transcript)])), true);
  assert.deepEqual(Buffer.from(result.response.confirm, 'base64'), Buffer.from(confirmationFor(result.session.confirmation, hs1, result.response.e_c)));
});

test('browser WebSocket factory completes HS1/HS2 and remembers nonce across reconnects', async () => {
  const serverSigning = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
  const serverStatic = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const serverEphemeral = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const clientStatic = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const clientSigning = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
  const hs1 = { v: 1, kid: 'key-1', ts: 1700000000, nonce_s: 'one-time', e_h: b64(await crypto.subtle.exportKey('raw', serverEphemeral.publicKey)), sig_h: '' };
  hs1.sig_h = b64(await crypto.subtle.sign('Ed25519', serverSigning.privateKey, new TextEncoder().encode(makeHandshakeTranscript(hs1))));
  const sockets = [];
  let firstFlight = hs1;
  class FakeSocket extends EventTarget {
    readyState = 0;
    sent = [];
    constructor() {
      super();
      sockets.push(this);
      queueMicrotask(() => {
        this.readyState = 1;
        this.dispatchEvent(new Event('open'));
        this.dispatchEvent(new MessageEvent('message', { data: JSON.stringify(firstFlight) }));
      });
    }
    send(data) { this.sent.push(data); }
    close() { this.readyState = 3; this.dispatchEvent(new Event('close')); }
  }
  const factory = createWebSocketSecureSocketFactory('wss://example.invalid/harness/ws', {
    serverSigningKey: serverSigning.publicKey,
    serverStaticKey: serverStatic.publicKey,
    clientStaticKey: clientStatic.privateKey,
    clientSigningKey: clientSigning.privateKey,
    nowSeconds: hs1.ts,
    timeoutMs: 500,
  }, () => new FakeSocket());
  const opened = await factory();
  assert.deepEqual(Object.keys(JSON.parse(sockets[0].sent[0])).sort(), ['confirm', 'e_c', 'sig_c', 'v']);
  assert.ok(opened.channel);
  await assert.rejects(factory(), /nonce_replay/);
  firstFlight = { type: 'challenge', v: 1, kid: hs1.kid, nonce_s: 'legacy' };
  await assert.rejects(factory(), /unsupported_legacy_hts1_handshake/);
  assert.equal(sockets.at(-1).sent.length, 0);
  assert.equal(sockets.at(-1).readyState, 3);
});

test('transport reconnects with a fresh channel and refuses cross-processor messages', async () => {
  const a = { instanceId: 'i', accountUuid: 'a', workspaceUuid: 'w', processorUuid: 'p1', processorKind: 'agent' };
  const b = { ...a, processorUuid: 'p2' };
  const sent = [];
  let opened = 0;
  let closeListener;
  let frameListener;
  const decoded = [];
  const keys = { clientToHost: new Uint8Array(32).fill(1), hostToClient: new Uint8Array(32).fill(2), confirmation: new Uint8Array(32) };
  const transport = new ReconnectingHarnessTransport(a, async () => {
    opened += 1;
    const peer = new SecureChannel({ ...keys, hostToClient: keys.clientToHost, clientToHost: keys.hostToClient }, 'kid');
    const socket = {
      send: (frame) => {
        sent.push(frame);
        const payload = peer.decode(frame);
        decoded.push(payload);
        if (payload.type === 'authenticate') frameListener(peer.encode({ type: 'authenticated', account_uuid: 'a',
          workspace_uuid: 'w', csrf_token: `proof-${opened}` }));
      },
      close() {},
      onClose: (callback) => { closeListener = callback; },
      onFrame: (callback) => { frameListener = callback; },
    };
    return { socket, channel: new SecureChannel(keys, 'kid') };
  }, async () => 'fixture-user-token');
  await transport.send(a, 'c1', 'm1', 'first');
  const received = [];
  transport.onMessage((message) => received.push(message));
  frameListener({ v: 1, kid: 'kid', seq: '1', kind: 'ws', box: b64(seal(keys.hostToClient, 1n, new TextEncoder().encode('{"type":"message","role":"assistant"}'))) });
  assert.deepEqual(received, [{ type: 'message', role: 'assistant' }]);
  await assert.rejects(transport.send(b, 'c2', 'm2', 'wrong processor'), /processor_session_mismatch/);
  closeListener();
  await transport.send(a, 'c1', 'm3', 'after reconnect');
  assert.equal(opened, 2);
  assert.deepEqual(decoded.map((frame) => frame.type), ['authenticate', 'message', 'authenticate', 'message']);
  assert.deepEqual(decoded[0], { type: 'authenticate', auth: { kind: 'user_token', token: 'fixture-user-token' }, workspace_uuid: 'w' });
  assert.ok(sent.every((frame) => !JSON.stringify(frame).includes('fixture-user-token')));
  assert.equal(decoded[1].csrf_token, 'proof-1');
  assert.equal(decoded[3].csrf_token, 'proof-2');
  assert.ok(decoded.filter((frame) => frame.type === 'message').every((frame) => !('auth' in frame)));
  assert.equal(conversationScopeKey(a), conversationScopeKey({ ...a }));
  transport.close();
});

test('transport retries an idempotent message once after a socket send failure', async () => {
  const selection = { instanceId: 'i', accountUuid: 'a', workspaceUuid: 'w', processorUuid: 'p', processorKind: 'agent' };
  const keys = { clientToHost: new Uint8Array(32).fill(1), hostToClient: new Uint8Array(32).fill(2), confirmation: new Uint8Array(32) };
  let opens = 0;
  let fail = true;
  const sent = [];
  const transport = new ReconnectingHarnessTransport(selection, async () => {
    opens += 1;
    let listener;
    const peer = new SecureChannel({ ...keys, hostToClient: keys.clientToHost, clientToHost: keys.hostToClient }, 'kid');
    return {
      channel: new SecureChannel(keys, 'kid'),
      socket: {
        send(frame) {
          const payload = peer.decode(frame);
          if (payload.type === 'authenticate') {
            listener(peer.encode({ type: 'authenticated', account_uuid: 'a', workspace_uuid: 'w', csrf_token: 'proof' }));
          } else if (fail) {
            fail = false;
            throw new Error('socket_closed');
          } else sent.push(payload);
        },
        close() {}, onClose() {}, onFrame(callback) { listener = callback; },
      },
    };
  }, async () => 'token');
  await transport.send(selection, 'conversation', 'stable-message-id', 'content');
  assert.equal(opens, 2);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].message_id, 'stable-message-id');
  transport.close();
});

test('chat cannot send before account and workspace authentication succeeds', async () => {
  const selection = { instanceId: 'i', accountUuid: 'a', workspaceUuid: 'w', processorUuid: 'p', processorKind: 'agent' };
  for (const reply of [undefined, { type: 'authenticated', account_uuid: 'other', workspace_uuid: 'w', csrf_token: 'proof' },
    { type: 'authenticated', account_uuid: 'a', workspace_uuid: 'other', csrf_token: 'proof' }]) {
    const keys = { clientToHost: new Uint8Array(32).fill(1), hostToClient: new Uint8Array(32).fill(2), confirmation: new Uint8Array(32) };
    const peer = new SecureChannel({ ...keys, hostToClient: keys.clientToHost, clientToHost: keys.hostToClient }, 'kid');
    let listener;
    let closed = false;
    const sent = [];
    const transport = new ReconnectingHarnessTransport(selection, async () => ({
      socket: {
        send(frame) { sent.push(peer.decode(frame)); if (reply) listener(peer.encode(reply)); },
        close() { closed = true; }, onClose() {}, onFrame(callback) { listener = callback; },
      },
      channel: new SecureChannel(keys, 'kid'),
    }), async () => 'token', 10);
    await assert.rejects(transport.send(selection, 'c', 'm', 'text'), reply ? /chat_authentication_rejected/ : /chat_authentication_timeout/);
    assert.deepEqual(sent.map((frame) => frame.type), ['authenticate']);
    assert.equal(closed, true);
    transport.close();
  }
});

test('Harness grant transport authenticates the fresh encrypted socket with OAuth', async () => {
  const selection = { instanceId: 'instance', accountUuid: 'account', workspaceUuid: 'workspace', processorUuid: 'processor', processorKind: 'agent' };
  const keys = { clientToHost: new Uint8Array(32).fill(7), hostToClient: new Uint8Array(32).fill(9), confirmation: new Uint8Array(32) };
  const peer = new SecureChannel({ ...keys, hostToClient: keys.clientToHost, clientToHost: keys.hostToClient }, 'kid');
  const sent = [];
  let listener;
  const transport = new ReconnectingHarnessTransport(selection, async () => ({
    socket: {
      send(frame) {
        const message = peer.decode(frame);
        sent.push(message);
        if (message.type === 'authenticate') listener(peer.encode({ type: 'authenticated', account_uuid: 'account', workspace_uuid: 'workspace', csrf_token: 'proof' }));
        else listener(peer.encode({ type: 'accepted' }));
      },
      close() {}, onClose() {}, onFrame(callback) { listener = callback; },
    },
    channel: new SecureChannel(keys, 'kid'),
  }), async () => 'harness-access-token', 1000, 'oauth');
  await transport.send(selection, 'conversation', 'message', 'hello');
  assert.deepEqual(sent[0], { type: 'authenticate', auth: { kind: 'oauth', token: 'harness-access-token' }, workspace_uuid: 'workspace' });
  assert.equal(sent[1].csrf_token, 'proof');
  transport.close();
});
