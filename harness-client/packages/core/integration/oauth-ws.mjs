import assert from 'node:assert/strict';
import WebSocket from '../../relay/node_modules/ws/index.js';
import { createWebSocketSecureSocketFactory } from '../dist/transport.js';

const fixture = JSON.parse(process.env.HARNESS_OAUTH_WS_FIXTURE ?? 'null');
if (!fixture) throw new Error('HARNESS_OAUTH_WS_FIXTURE is required');
const bytes = (value) => Buffer.from(value, 'base64');
const [serverStaticKey, serverSigningKey, clientStaticKey, clientSigningKey] = await Promise.all([
  crypto.subtle.importKey('raw', bytes(fixture.serverX), 'X25519', false, []),
  crypto.subtle.importKey('raw', bytes(fixture.serverEd), 'Ed25519', false, ['verify']),
  crypto.subtle.importKey('pkcs8', bytes(fixture.clientX), 'X25519', false, ['deriveBits']),
  crypto.subtle.importKey('pkcs8', bytes(fixture.clientEd), 'Ed25519', false, ['sign']),
]);
const makeFactory = () => createWebSocketSecureSocketFactory(fixture.url, {
  expectedKid: fixture.kid,
  serverStaticKey,
  serverSigningKey,
  clientStaticKey,
  clientSigningKey,
  timeoutMs: 4000,
}, (endpoint) => new WebSocket(endpoint, { headers: { Origin: 'http://127.0.0.1' } }));

async function connectAndAuthenticate(workspaceId = fixture.workspaceId) {
  const { socket, channel } = await makeFactory()();
  const frames = [];
  const buffered = [];
  const waiters = [];
  const nextFrame = () => new Promise((resolve, reject) => {
    if (buffered.length) return resolve(buffered.shift());
    const timer = setTimeout(() => reject(new Error('Timed out waiting for encrypted server frame')), 3000);
    waiters.push({ resolve: (frame) => { clearTimeout(timer); resolve(frame); }, reject });
  });
  socket.onFrame((frame) => {
    try {
      const message = channel.decode(frame);
      const waiter = waiters.shift();
      if (waiter) waiter.resolve(message);
      else buffered.push(message);
    } catch (error) { for (const waiter of waiters.splice(0)) waiter.reject(error); }
  });
  socket.onClose(() => { for (const waiter of waiters.splice(0)) waiter.reject(new Error('WebSocket closed')); });
  socket.send(channel.encode({ type: 'authenticate', workspace_uuid: workspaceId,
    auth: { kind: 'oauth', token: fixture.accessToken } }));
  return { socket, channel, nextFrame, workspaceId };
}

const message = (workspaceId) => ({ type: 'message', processor_kind: 'agent', processor_uuid: fixture.processorId,
  conversation_id: 'oauth-validation', workspace_uuid: workspaceId, content: 'authorization check' });

// The OAuth grant is pinned to one Workspace: presenting another Workspace in
// the encrypted first frame must fail authentication and close the socket.
const wrongWorkspace = await connectAndAuthenticate(fixture.otherWorkspaceId);
await assert.rejects(wrongWorkspace.nextFrame(), /Timed out waiting|WebSocket closed/);

// Confirm the valid OAuth first frame before checking per-message Workspace
// pinning on the authenticated connection.
const live = await connectAndAuthenticate();
live.socket.send(live.channel.encode(message(fixture.workspaceId)));
assert.equal((await live.nextFrame()).code, 'processor_forbidden');
live.socket.send(live.channel.encode(message(fixture.otherWorkspaceId)));
assert.equal((await live.nextFrame()).code, 'workspace_forbidden');

// Authenticate a new live session, revoke its device through LangBot's actual
// revocation route, then prove the next encrypted message evicts that session.
const revoke = await fetch(fixture.revokeUrl, {
  method: 'POST', headers: { Authorization: `Bearer ${fixture.accessToken}` },
});
assert.equal(revoke.status, 200, `device revoke returned HTTP ${revoke.status}`);
const receipt = await revoke.json();
assert.equal(receipt.code, 0, `device revoke returned ${receipt.msg}`);
live.socket.send(live.channel.encode(message(fixture.workspaceId)));
await new Promise((resolve, reject) => {
  const timer = setTimeout(() => reject(new Error('Revoked device session remained connected')), 3000);
  live.socket.onClose(() => { clearTimeout(timer); resolve(); });
});
console.log('PASS: OAuth HTS1 auth accepted; cross-Workspace frame denied; device revocation closed the next-message session');
