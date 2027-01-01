import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const {
  managementActions,
  validName,
  programList,
  pairingEndpoint,
  pairingCommand,
  setupCommand,
} = loadTs(
  new URL('../../src/app/home/runtimes/runtimePairing.ts', import.meta.url),
);

test('names are display text, independent of runtime identifiers', () => {
  for (const name of ['Build PC', '电脑', '🛠'.repeat(64)])
    assert.ok(validName(name));
  for (const name of ['', '   ', 'a'.repeat(65), 'one\ntwo'])
    assert.equal(validName(name), false);
});

test('management actions follow ownership, pairing and connection state', () => {
  const host = { manageable: true, paired: true, mine: true, status: 'online' };
  const none = { edit: false, revoke: false, cancel: false };
  for (const status of ['online', 'offline']) {
    assert.deepEqual(managementActions({ ...host, status }), {
      ...none,
      edit: true,
      revoke: true,
    });
    assert.deepEqual(managementActions({ ...host, status, mine: false }), {
      ...none,
      revoke: true,
    });
  }
  for (const status of ['pending', 'expired']) {
    assert.deepEqual(managementActions({ ...host, status }), {
      ...none,
      cancel: true,
    });
  }
  for (const change of [
    { status: 'revoked' },
    { manageable: false },
    { paired: false },
  ]) {
    assert.deepEqual(managementActions({ ...host, ...change }), none);
  }
});

test('missing adapters, local approvals and executable detection are distinct', () => {
  const list = programList({
    harnesses: ['codex', 'custom'],
    detected: ['codex', 'gemini'],
    missing_adapters: ['claude-code'],
  });
  assert.deepEqual(
    list.map((item) => [item.id, item.status]),
    [
      ['codex', 'approved'],
      ['custom', 'approved'],
      ['gemini', 'unapproved'],
      ['claude-code', 'adapter'],
    ],
  );
});

test('pairing commands use the Core base path and allow HTTP only on loopback', () => {
  for (const addr of [
    'http://127.0.0.1:5300',
    'http://localhost:5300',
    'http://[::1]:5300',
    'https://core.example.org:8443/team-1',
  ]) {
    assert.equal(pairingEndpoint(addr + '/'), addr);
  }
  const code = 'lbp_' + 'a'.repeat(32);
  assert.ok(
    pairingCommand('https://core.example.org/ui/', code) ===
      'lbctl runtime pair --endpoint https://core.example.org/ui --code ' +
        code,
  );
  assert.ok(
    pairingCommand('http://[::1]:5300', code)?.includes('"http://[::1]:5300"'),
  );
});

test('malformed input never becomes part of a shell command', () => {
  const code = 'lbp_' + 'a'.repeat(32);
  for (const url of [
    'http://core.example.org',
    'http://127.0.0.1.host',
    'file:///tmp/a',
    'https://',
    'https://name@core.example.org',
    'https://a:0',
    'https://a:67890',
    'https://a?x',
    'https://a#anchor',
    'https://a/../x',
    'https://a/a b',
    'https://a/;x',
    'https://a/$x',
    'https://a/\nfoo',
    'https://a/%20',
    'https://a/quote"',
  ]) {
    assert.equal(pairingCommand(url, code), null);
    for (const method of ['unix', 'windows'])
      assert.equal(setupCommand(url, method, true, false), null);
  }
  for (const invalid of [
    code.slice(1),
    code.slice(0, -1),
    code + '1',
    code + '\n',
    code.slice(0, -1) + '$',
  ]) {
    assert.equal(pairingCommand('https://core.example.org', invalid), null);
  }
});

test('only a browser challenge can continue activation after sign-in', () => {
  const { runtimeActivationLink } = loadTs(
    new URL('../../src/app/infra/pending-deep-link.ts', import.meta.url),
  );
  const path = '/home/runtimes/activate';
  const hash = '#' + 'a'.repeat(32);
  assert.equal(runtimeActivationLink(path, hash), path + hash);
  for (const invalid of [
    hash + 'abc',
    hash.slice(1),
    hash + '?next=https://bad',
    '#' + 'a'.repeat(43),
    '#' + 'a'.repeat(31) + '/',
  ]) {
    assert.equal(runtimeActivationLink(path, invalid), null);
  }
  assert.equal(runtimeActivationLink('//bad.example', hash), null);
});
