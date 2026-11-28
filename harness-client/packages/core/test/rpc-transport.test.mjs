import assert from 'node:assert/strict';
import { test } from 'node:test';
import { Hts1HttpRpcTransport } from '../dist/rpc-transport.js';
import { makeHandshakeTranscript } from '../dist/transport.js';

const b64 = (bytes) => Buffer.from(bytes).toString('base64');

test('HTS1 HTTP transport pins origin, encrypts password params, and binds the one-shot challenge', async () => {
  const serverSigning = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
  const serverStatic = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const serverEphemeral = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const clientStatic = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const clientSigning = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
  const hs1 = { v: 1, kid: 'server-key', ts: 1700000000, nonce_s: 'rpc-nonce',
    e_h: b64(await crypto.subtle.exportKey('raw', serverEphemeral.publicKey)), sig_h: '' };
  hs1.sig_h = b64(await crypto.subtle.sign('Ed25519', serverSigning.privateKey,
    new TextEncoder().encode(makeHandshakeTranscript(hs1))));
  const calls = [];
  const fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    calls.push({ url: String(url), init, body });
    return new Response(JSON.stringify(calls.length === 1 ? { v: 1, hs1 } : { v: 1 }),
      { status: 200, headers: { 'Content-Type': 'application/json' } });
  };
  const rpc = new Hts1HttpRpcTransport({ baseUrl: 'https://instance.example/', harnessId: 'pending-1', deviceKid: 'device-1', kid: 'server-key' }, {
    expectedKid: 'server-key',
    serverSigningKey: serverSigning.publicKey,
    serverStaticKey: serverStatic.publicKey,
    clientStaticKey: clientStatic.privateKey,
    clientSigningKey: clientSigning.privateKey,
    nowSeconds: hs1.ts,
    fetch,
    requestId: () => 'rpc-1',
  });

  await assert.rejects(rpc.request({ method: 'POST', path: '/oauth/token', body: {
    grant_type: 'password', username: 'alice@example.test', password: 'secret',
    binding_id: 'pending-1', client_id: 'harness', device_id: 'device-1', workspace_uuid: 'workspace-1',
  } }), /invalid_rpc_response_frame/);
  assert.equal(calls.length, 2);
  assert.equal(calls[0].url, 'https://instance.example/api/v1/harness/rpc/handshake');
  assert.deepEqual(calls[0].body, { v: 1, harness_id: 'pending-1', device_kid: 'device-1', pinned_kid: 'server-key' });
  assert.equal(calls[1].url, 'https://instance.example/api/v1/harness/rpc');
  assert.equal(calls[1].body.nonce_s, 'rpc-nonce');
  assert.equal(calls[1].body.pinned_kid, 'server-key');
  assert.equal(calls[1].body.frame.kind, 'rpc');
  assert.equal(calls[1].body.frame.seq, '0');
  assert.ok(calls[1].body.frame.box);
  assert.ok(!JSON.stringify(calls[1].body).includes('secret'));
  assert.ok(!JSON.stringify(calls[1].body).includes('alice@example.test'));
  assert.equal(calls[1].init.credentials, 'omit');
  assert.equal(calls[1].init.cache, 'no-store');
});
