import assert from 'node:assert/strict';
import { test } from 'node:test';
import { WorkspaceOAuthSession } from '../dist/oauth-session.js';

const device = 'device-1';
const workspace = 'workspace-1';
const binding = '7a2aabf8-7ac0-4c35-ad84-0c4769d294d9';
function harnessRpc(handler) {
  const calls = [];
  return { calls, request: async (request) => { calls.push(request); return handler(request, calls.length); } };
}
const grant = (n) => ({ status: 200, body: { code: 0, data: { access_token: `access-${n}`, refresh_token: `refresh-${n}`, expires_in: 3600 } } });

test('password grant and workspace requests put credentials and OAuth tokens only in encrypted RPC payloads', async () => {
  const rpc = harnessRpc((request, n) => n === 1 ? grant(1) : { status: 200, body: { workspaces: [] } });
  const session = new WorkspaceOAuthSession(rpc, 'https://instance.example', binding, device, workspace);
  assert.deepEqual(await session.signIn('person@example.test', 'private-password'), { state: 'ready' });
  const auth = rpc.calls[0];
  assert.equal(auth.path, '/oauth/token');
  assert.equal(auth.auth, undefined);
  assert.equal(auth.headers, undefined);
  assert.deepEqual(auth.body, { grant_type: 'password', username: 'person@example.test', password: 'private-password',
    binding_id: binding, client_id: 'harness', device_id: device, workspace_uuid: workspace });
  await session.get('/api/v1/workspaces/bootstrap');
  assert.deepEqual(rpc.calls[1].headers, { 'X-Workspace-Id': workspace });
  assert.deepEqual(rpc.calls[1].auth, { kind: 'oauth', token: 'access-1' });
  session.close();
});

test('2FA uses a same-instance browser handoff and polls without exposing a code field', async () => {
  const rpc = harnessRpc((_, n) => n === 1
    ? { status: 428, body: { code: 'totp_required', handoff_ticket: 'ticket', handoff_url: '/oauth/handoff?ticket=ticket', expires_in: 300 } }
    : n === 2 ? { status: 400, body: { code: 'authorization_pending' } } : grant(3));
  const session = new WorkspaceOAuthSession(rpc, 'https://instance.example', binding, device, workspace);
  const outcome = await session.signIn('user', 'password');
  assert.equal(outcome.state, 'handoff');
  assert.equal(outcome.url, 'https://instance.example/oauth/handoff?ticket=ticket');
  assert.equal(await session.pollHandoff(), 'pending');
  assert.equal(await session.pollHandoff(), 'ready');
  assert.equal(rpc.calls[1].body.grant_type, 'urn:langbot:handoff');
  assert.equal(rpc.calls[1].body.handoff_ticket, 'ticket');
  assert.equal('totp_code' in rpc.calls[1].body, false);
  assert.equal(await session.accessToken(), 'access-3');
});

test('refresh rotates once for concurrent callers and never replays a rejected grant', async () => {
  let now = 0;
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const rpc = harnessRpc(async (_, n) => {
    if (n === 1) return grant(1);
    if (n === 2) { await gate; return grant(2); }
    throw new Error('refresh replay');
  });
  const session = new WorkspaceOAuthSession(rpc, 'https://instance.example', binding, device, workspace, () => now);
  await session.signIn('user', 'password');
  now = 3_600_000;
  const a = session.accessToken();
  const b = session.accessToken();
  release();
  assert.deepEqual(await Promise.all([a, b]), ['access-2', 'access-2']);
  assert.equal(rpc.calls.filter((call) => call.body?.grant_type === 'refresh_token').length, 1);
  now += 3_600_000;
  await assert.rejects(session.accessToken(), /refresh replay/);
  await assert.rejects(session.accessToken(), /oauth_sign_in_required/);
  assert.equal(rpc.calls.filter((call) => call.body?.grant_type === 'refresh_token').length, 2);
});

test('rejects an external 2FA handoff URL, a changed workspace and invalid RPC paths', async () => {
  const rpc = harnessRpc(() => ({ status: 428, body: { code: 'totp_required', handoff_ticket: 'ticket',
    handoff_url: 'https://attacker.example/oauth/handoff?ticket=ticket', expires_in: 60 } }));
  const session = new WorkspaceOAuthSession(rpc, 'https://instance.example', binding, device, workspace);
  await assert.rejects(session.signIn('user', 'password'), /invalid_oauth_handoff/);
  assert.throws(() => new WorkspaceOAuthSession(rpc, 'https://instance.example', binding, device, ''), /invalid_oauth_scope/);
  await assert.rejects(session.get('/oauth/token'), /invalid_rpc_path/);
});

test('lists authorized workspaces and rotates the grant when workspace selection changes', async () => {
  const rpc = harnessRpc((request, n) => {
    if (n === 1) return grant(1);
    if (n === 2) return { status: 200, body: { workspace_uuid: workspace,
      workspaces: [{ id: workspace, label: 'Personal' }, { id: 'team-2', label: 'Team' }] } };
    if (n === 3) return { status: 200, body: { ...grant(2).body.data, workspace_uuid: 'team-2' } };
    return { status: 200, body: { workspaces: [] } };
  });
  const session = new WorkspaceOAuthSession(rpc, 'https://instance.example', binding, device, workspace);
  await session.signIn('person@example.test', 'private-password');
  assert.deepEqual(await session.listWorkspaces(), [
    { id: workspace, label: 'Personal' }, { id: 'team-2', label: 'Team' },
  ]);
  await session.selectWorkspace('team-2');
  assert.equal(session.workspaceId, 'team-2');
  await session.get('/api/v1/workspaces/bootstrap');
  assert.equal(rpc.calls[2].path, '/api/v1/harness/workspaces/select');
  assert.deepEqual(rpc.calls[2].body, { workspace_uuid: 'team-2' });
  assert.equal(rpc.calls[3].headers['X-Workspace-Id'], 'team-2');
  assert.deepEqual(rpc.calls[3].auth, { kind: 'oauth', token: 'access-2' });
  session.close();
});
