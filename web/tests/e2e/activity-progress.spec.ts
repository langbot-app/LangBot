import { expect, test, type WebSocketRoute } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import { installLangBotApiMocks } from './fixtures/langbot-api';

test('debug chat shows activity separately and clears it on answer and session switch', async ({
  page,
}) => {
  await page.clock.install();
  await installLangBotApiMocks(page, { authenticated: true });
  let person!: WebSocketRoute;
  let group!: WebSocketRoute;
  const connected = JSON.stringify({
    type: 'connected',
    connection_id: 'test',
  });
  await page.routeWebSocket('**/api/v1/pipelines/*/ws/**', (ws) => {
    ws.onMessage((raw) => {
      if (JSON.parse(String(raw)).type !== 'authenticate') return;
      if (new URL(ws.url()).searchParams.get('session_type') === 'group') {
        group = ws;
      } else {
        person = ws;
        ws.send(connected);
      }
    });
  });
  await page.goto('/home/pipelines?id=pipeline-workbench');
  const debug = page.getByRole('region', { name: 'Debug Chat' });
  await expect(debug.getByText('Connected', { exact: true })).toBeVisible({
    timeout: 20_000,
  });
  const send = (type: string, content: string, extra = {}) =>
    person.send(
      JSON.stringify({
        type,
        session_type: 'person',
        data: {
          content,
          timestamp: new Date().toISOString(),
          is_final: false,
          ...extra,
        },
      }),
    );
  send('activity', '<img src=x onerror=alert(1)>');
  await expect(debug.getByRole('status')).toHaveText(
    '●<img src=x onerror=alert(1)>',
  );
  await expect(debug.getByRole('status').locator('img')).toHaveCount(0);
  send('activity', 'Searching docs');
  await expect(debug.getByRole('status')).toContainText('Searching docs');
  send('response', 'Final answer', {
    id: 3,
    role: 'assistant',
    is_final: true,
    message_chain: [{ type: 'Plain', text: 'Final answer' }],
  });
  await expect(debug.getByRole('status')).toHaveCount(0);
  await expect(debug.getByText('Final answer', { exact: true })).toBeVisible();
  send('activity', 'Another tool');
  await expect(debug.getByRole('status')).toContainText('Another tool');
  await page.clock.fastForward(31000);
  await expect(debug.getByRole('status')).toHaveCount(0);
  send('activity', 'Switching session');
  await expect(debug.getByRole('status')).toContainText('Switching session');
  // Keep the old client alive across the switch. Otherwise the transport
  // filters late frames before they can reach the mounted chat.
  const release = await page.evaluateHandle(async () => {
    const path = '/src/app/infra/websocket/WebSocketClient.ts';
    const { WebSocketClient } = await import(path);
    const client: { disconnect(): void } = WebSocketClient.prototype;
    const disconnect = client.disconnect;
    let close: () => void;
    client.disconnect = function () {
      client.disconnect = disconnect;
      close = () => disconnect.call(this);
    };
    return () => close();
  });
  await debug.getByRole('button', { name: 'Group Chat' }).click();
  await expect(debug.getByRole('status')).toHaveCount(0);
  await expect.poll(() => Boolean(group)).toBe(true);
  person.send(connected);
  await page.evaluate(() => new Promise(requestAnimationFrame));
  await expect(debug.locator('textarea')).toBeDisabled();
  group.send(connected);
  await expect(debug.getByText('Connected', { exact: true })).toBeVisible();
  send('response', 'Private reply', {
    id: 4,
    role: 'assistant',
    message_chain: [{ type: 'Plain', text: 'Private reply' }],
  });
  send('activity', 'Private activity');
  person.send(JSON.stringify({ type: 'broadcast', message: 'Private notice' }));
  person.send(JSON.stringify({ type: 'error', message: 'Private error' }));
  await person.close();
  await release.evaluate((close) => close());
  await page.evaluate(() => new Promise(requestAnimationFrame));
  await expect(debug.getByText('Connected', { exact: true })).toBeVisible();
  // Inspect now, before transient notices have a chance to disappear.
  const stale = page.getByText(
    /Private reply|Private activity|Private notice|WebSocket connection error/,
  );
  expect(await stale.count()).toBe(0);
});

test('embedded widget keeps activity out of answer bubbles', async ({
  page,
}) => {
  await page.route('https://widget.test/**', (route) =>
    route.fulfill({
      contentType: 'text/html',
      body: '<html><body></body></html>',
    }),
  );
  await page.goto('https://widget.test/');
  let socket: WebSocketRoute;
  await page.routeWebSocket('**/api/v1/embed/**', (ws) => {
    socket = ws;
  });
  const widget = fs
    .readFileSync(
      path.resolve('../src/langbot/templates/embed/widget.js'),
      'utf8',
    )
    .replaceAll('__LANGBOT_BASE_URL__', 'https://widget.test')
    .replaceAll('__LANGBOT_BOT_UUID__', 'bot');
  await page.addScriptTag({ content: widget });
  await page.locator('.lb-bubble').click();
  await expect.poll(() => Boolean(socket)).toBe(true);
  socket!.send(
    JSON.stringify({
      type: 'activity',
      session_type: 'person',
      data: { content: '<script>bad()</script>', is_final: false },
    }),
  );
  await expect(page.getByRole('status')).toHaveText('<script>bad()</script>');
  await expect(page.locator('.lb-msg-assistant')).toHaveCount(0);
  socket!.send(
    JSON.stringify({
      type: 'response',
      session_type: 'person',
      data: {
        id: 4,
        role: 'assistant',
        content: 'Final answer',
        is_final: true,
      },
    }),
  );
  await expect(page.getByRole('status')).toHaveCount(0);
  await expect(page.locator('.lb-msg-assistant')).toHaveCount(1);
  await expect(page.locator('.lb-msg-assistant')).toContainText('Final answer');
});
