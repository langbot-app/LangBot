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

function setup(useEffect = () => {}) {
  const state = [];
  const pending = [];
  let cursor;
  const render = new Function(
    'useState',
    'useRef',
    'useCallback',
    'useEffect',
    'backendClient',
    hook + '\nreturn useBoxStatus;',
  )(
    (initial) => {
      const slot = cursor++;
      if (!(slot in state)) state[slot] = initial;
      return [state[slot], (value) => (state[slot] = value)];
    },
    (current) => (state[cursor++] ??= { current }),
    (fn) => fn,
    useEffect,
    {
      getBoxStatus: () => {
        const request = Promise.withResolvers();
        pending.push(request);
        return request.promise;
      },
    },
  );
  function read(refreshMs) {
    cursor = 0;
    return render(refreshMs);
  }
  return { read, pending };
}

test('only the newest Box poll controls stdio availability and hints', async () => {
  const { read, pending } = setup();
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

test('slow Box polls settle before rescheduling and stop on cleanup', async () => {
  const { setTimeout, clearTimeout } = globalThis;
  let now = 0;
  const timers = new Map();
  globalThis.setTimeout = (callback, delay) => {
    timers.set(callback, now + delay);
    return callback;
  };
  globalThis.clearTimeout = (id) => timers.delete(id);
  function advance(ms) {
    now += ms;
    for (const [callback, due] of timers) {
      if (due <= now) {
        timers.delete(callback);
        callback();
      }
    }
  }

  try {
    let cleanup;
    const { read, pending } = setup((effect) => {
      cleanup ??= effect();
    });
    read(50);
    advance(100);
    assert.equal(pending.length, 1);
    assert.equal(timers.size, 0);
    const status = { available: true };
    pending[0].resolve(status);
    await pending[0].promise;
    await Promise.resolve();
    assert.equal(read(50).status, status);
    assert.equal(read(50).loading, false);
    advance(49);
    assert.equal(pending.length, 1);
    advance(1);
    assert.equal(pending.length, 2);

    cleanup();
    pending[1].resolve({ available: false });
    await pending[1].promise;
    await Promise.resolve();
    assert.equal(read(50).status, status);
    assert.equal(timers.size, 0);

    // Unmount between polls with a real timeout pending in the fake clock.
    cleanup = undefined;
    read(50);
    pending[2].resolve(status);
    await pending[2].promise;
    await Promise.resolve();
    assert.equal(timers.size, 1);
    cleanup();
    assert.equal(timers.size, 0);
    advance(50);
    assert.equal(pending.length, 3);
  } finally {
    globalThis.setTimeout = setTimeout;
    globalThis.clearTimeout = clearTimeout;
  }
});
