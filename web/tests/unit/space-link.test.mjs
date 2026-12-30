import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import ts from 'typescript';

const source = readFileSync(
  new URL('../../src/lib/space-link.ts', import.meta.url),
  'utf8',
);
const load = new Function(
  'exports',
  'window',
  'document',
  ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
    },
  }).outputText,
);

function visit(href, referrer = '') {
  const exports = {};
  const window = { location: new URL(href) };
  load(exports, window, { referrer });
  window.location = new URL('/login', window.location);
  return exports.spaceLink;
}

const authorize =
  'https://space.langbot.app/auth/authorize?state=a%2Bb&redirect_uri=https%3A%2F%2Fcloud.langbot.app%2Fauth%3Fmode%3Dbind';

test('Cloud preserves the landing campaign through login without copying private parameters', () => {
  const link = visit(
    'https://cloud.langbot.app/?utm_source=docs&utm_content=zh%2Fguide&utm_medium=referral&state=wrong&code=secret#token=test',
  );
  const url = new URL(link(authorize, 'login'));
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    state: 'a+b',
    redirect_uri: 'https://cloud.langbot.app/auth?mode=bind',
    utm_source: 'docs',
    utm_content: 'zh/guide',
    utm_medium: 'referral',
  });
  assert.equal(url.hash, '');
});

test('distinguishes Cloud invitations, website, self-hosted and configured campaigns', () => {
  const invitation = visit(
    'https://cloud.langbot.app/invitations/accept#token=secret',
  );
  assert.equal(
    new URL(invitation(authorize, 'login')).searchParams.get('utm_medium'),
    'invitation',
  );
  const fromSite = visit('https://cloud.langbot.app/', 'https://langbot.app/');
  assert.equal(
    new URL(fromSite(authorize, 'login')).searchParams.get('utm_source'),
    'langbot_site',
  );
  const local = visit('https://instance.example/?ref=private');
  const market = new URL(
    local('https://space.langbot.app/market?type=plugin#x', 'wizard'),
  );
  assert.equal(market.searchParams.get('utm_source'), 'local_webui');
  assert.equal(market.searchParams.get('utm_content'), 'wizard');
  assert.equal(market.searchParams.get('type'), 'plugin');
  assert.equal(market.hash, '#x');
  for (const destination of [
    '/provider',
    'https://custom.example/',
    authorize + '&ref=partner',
  ]) {
    assert.equal(local(destination, 'login'), destination);
  }
});
