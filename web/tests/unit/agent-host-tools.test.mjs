import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import ts from 'typescript';

const source = fs.readFileSync(
  new URL(
    '../../src/app/home/agents/components/host-tool-policy.ts',
    import.meta.url,
  ),
  'utf8',
);
const compiled = ts.transpileModule(source, {
  compilerOptions: {
    module: ts.ModuleKind.CommonJS,
    target: ts.ScriptTarget.ES2022,
  },
}).outputText;
const loaded = { exports: {} };
new Function('module', 'exports', compiled)(loaded, loaded.exports);
const { loadHostToolPolicy, hostToolSelection, editHostToolPolicy } =
  loaded.exports;
const catalog = ['read', 'remember'];
const manual = { 'enable-all-tools': false, tools: ['read'] };

test('omitted Agent tool policy follows the active Runner without writing a snapshot', () => {
  const policy = loadHostToolPolicy({ runner: { id: 'local' } });
  assert.deepEqual(policy, {});
  assert.deepEqual(hostToolSelection(policy, {}, catalog), {
    automatic: true,
    selected: catalog,
  });
  assert.deepEqual(hostToolSelection(policy, manual, catalog), {
    automatic: false,
    selected: ['read'],
  });
  assert.deepEqual(
    hostToolSelection(policy, { 'enable-all-tools': false }, catalog).selected,
    [],
  );
});

test('automatic exclusions survive new tools and temporarily missing plugins', () => {
  const policy = loadHostToolPolicy({ excluded_tools: ['missing'] });
  const next = editHostToolPolicy(policy, catalog, ['read'], true);
  assert.deepEqual(next, { excluded_tools: ['missing', 'remember'] });
  const reopened = hostToolSelection(next, manual, [
    ...catalog,
    'missing',
    'new',
  ]);
  assert.deepEqual(reopened, { automatic: true, selected: ['read', 'new'] });
  assert.deepEqual(
    editHostToolPolicy(
      next,
      [...catalog, 'missing'],
      [...catalog, 'missing'],
      true,
    ),
    { excluded_tools: [] },
  );
});

test('explicit selections stay fixed, even all or none, and preserve missing tools', () => {
  for (const allowed_tools of [[], catalog]) {
    const policy = loadHostToolPolicy({ allowed_tools });
    assert.deepEqual(hostToolSelection(policy, {}, [...catalog, 'new']), {
      automatic: false,
      selected: allowed_tools,
    });
  }
  assert.deepEqual(
    editHostToolPolicy(
      { allowed_tools: ['missing'] },
      catalog,
      ['read'],
      false,
    ),
    {
      allowed_tools: ['missing', 'read'],
    },
  );
  assert.deepEqual(
    editHostToolPolicy({ excluded_tools: [] }, catalog, [], false),
    { allowed_tools: [] },
  );
});
