import test from 'node:test';
import assert from 'node:assert/strict';
import { openHandoffUrl } from '../dist/browser-handoff.js';

test('desktop handoff opens approval in the system browser', async () => {
  const calls = [];
  await openHandoffUrl('https://instance.example/oauth/handoff?ticket=one', {
    desktop: true,
    openExternal: async url => calls.push(['external', url]),
    openWindow: url => calls.push(['window', url]),
  });
  assert.deepEqual(calls, [['external', 'https://instance.example/oauth/handoff?ticket=one']]);
});

test('web handoff opens a new browser tab', async () => {
  const calls = [];
  await openHandoffUrl('https://instance.example/oauth/handoff?ticket=one', {
    desktop: false,
    openExternal: async url => calls.push(['external', url]),
    openWindow: url => calls.push(['window', url]),
  });
  assert.deepEqual(calls, [['window', 'https://instance.example/oauth/handoff?ticket=one']]);
});

test('desktop opener failure falls back to a browser tab', async () => {
  const calls = [];
  await openHandoffUrl('https://instance.example/oauth/handoff?ticket=one', {
    desktop: true,
    openExternal: async () => { throw new Error('no handler'); },
    openWindow: url => calls.push(url),
  });
  assert.deepEqual(calls, ['https://instance.example/oauth/handoff?ticket=one']);
});
