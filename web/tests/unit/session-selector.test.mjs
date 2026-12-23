import assert from 'node:assert/strict';
import test from 'node:test';
import { loadLocale, loadTs, locales } from './load-ts.mjs';

const session = loadTs(
  new URL(
    '../../src/app/home/components/session-select/session-value.ts',
    import.meta.url,
  ),
);
const save = loadTs(
  new URL(
    '../../src/app/home/components/dynamic-form/DynamicFormSaveValues.ts',
    import.meta.url,
  ),
);

test('hand-typed sessions use the person_/group_ launcher format', () => {
  const { validateSession } = session;
  assert.deepEqual(validateSession(' group_123 '), {
    ok: true,
    value: 'group_123',
    type: 'group',
    id: '123',
  });
  // IDs may themselves contain underscores.
  assert.equal(validateSession('person_wx_abc').value, 'person_wx_abc');
  assert.equal(validateSession('').reason, 'empty');
  assert.equal(validateSession('123').reason, 'format');
  assert.equal(validateSession('channel_1').reason, 'format');
  assert.equal(validateSession('group_1 2').reason, 'format');
  assert.equal(validateSession('group_').reason, 'format');
});

test('session type and wildcard rules are enforced', () => {
  const { validateSession } = session;
  assert.equal(
    validateSession('group_1', { types: ['person'] }).reason,
    'type',
  );
  // With a single allowed type a bare ID is prefixed.
  assert.equal(validateSession('42', { types: ['person'] }).value, 'person_42');
  assert.equal(validateSession('group_*').reason, 'wildcard');
  assert.equal(validateSession('*_42').reason, 'wildcard');
  const wild = { allowWildcard: true };
  assert.equal(validateSession('group_*', wild).value, 'group_*');
  assert.equal(validateSession('person_*', wild).value, 'person_*');
  assert.equal(validateSession('*_42', wild).value, '*_42');
  assert.equal(validateSession('*_*', wild).reason, 'format');
  assert.equal(
    validateSession('group_*', { allowWildcard: true, types: ['person'] })
      .reason,
    'type',
  );
});

test('candidates are grouped by bot in server order', () => {
  const groups = session.groupCandidatesByBot([
    { bot_uuid: 'a', bot_name: 'A', session: 'group_1' },
    { bot_uuid: 'b', bot_name: null, session: 'person_2' },
    { bot_uuid: 'a', bot_name: 'A', session: 'person_3' },
  ]);
  assert.deepEqual(
    groups.map((group) => [
      group.botName,
      group.items.map((item) => item.session),
    ]),
    [
      ['A', ['group_1', 'person_3']],
      ['b', ['person_2']],
    ],
  );
});

test('session selector values are controlled strings and string arrays', () => {
  const norm = save.normalizeDynamicFormFieldValue;
  assert.equal(norm({ name: 's', type: 'session-selector' }, undefined), '');
  assert.deepEqual(
    norm({ name: 'm', type: 'session-multi-selector' }, undefined),
    [],
  );
});

test('every locale has the session selector strings', () => {
  const keys = (object, prefix = '') =>
    Object.entries(object).flatMap(([key, value]) =>
      typeof value === 'object'
        ? keys(value, `${prefix}${key}.`)
        : [`${prefix}${key}`],
    );
  const expected = keys(loadLocale('en-US').sessionSelector).sort();
  for (const locale of locales) {
    assert.deepEqual(
      keys(loadLocale(locale).sessionSelector).sort(),
      expected,
      locale,
    );
  }
});
