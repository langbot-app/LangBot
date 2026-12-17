import assert from 'node:assert/strict';
import fs from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';

const source = fs.readFileSync(
  new URL('../../src/app/infra/hooks/useBoxStatus.ts', import.meta.url),
  'utf8',
);
const hook = stripTypeScriptTypes(source)
  .replace(/^import .*$/gm, '')
  .replace('export function', 'function');

test('only the newest Box poll controls stdio availability and hints', async () => {
  const state = [];
  const pending = [];
  let cursor;
  const render = new Function(
    'useState',
    'useRef',
    'useCallback',
    'useEffect',
    'httpClient',
    hook + '\nreturn useBoxStatus;',
  )(
    (initial) => {
      const slot = cursor++;
      if (!(slot in state)) state[slot] = initial;
      return [state[slot], (value) => (state[slot] = value)];
    },
    (current) => (state[cursor++] ??= { current }),
    (fn) => fn,
    () => {},
    {
      getBoxStatus: () => {
        const request = Promise.withResolvers();
        pending.push(request);
        return request.promise;
      },
    },
  );
  function read() {
    cursor = 0;
    return render();
  }
  const old = read().refresh();
  const fresh = read().refresh();
  pending[1].resolve({ available: true });
  await fresh;
  pending[0].resolve({ available: false, enabled: false });
  await old;
  assert.equal(read().available, true);
  const failure = read().refresh();
  pending[2].reject(new Error('offline'));
  await failure;
  assert.equal(read().available, false);
  assert.equal(read().hint, 'boxUnavailable');
  const disabled = read().refresh();
  pending[3].resolve({ available: false, enabled: false });
  await disabled;
  assert.equal(read().hint, 'boxDisabled');
});
