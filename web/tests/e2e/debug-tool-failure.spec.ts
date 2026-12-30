import { expect, test } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

test('a failed tool remains distinguishable from a recovered chat answer', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const answer = {
    id: 2,
    role: 'assistant',
    content: '579',
    message_chain: [{ type: 'Plain', text: '579' }],
    timestamp: '2026-01-02T03:04:05Z',
    is_final: true,
    tool_failed: true,
  };
  let saved = false;
  await page.route('**/ws/messages/person*', (route) =>
    route.fulfill({
      json: { code: 0, data: { messages: saved ? [answer] : [] } },
    }),
  );
  await page.routeWebSocket('**/api/v1/pipelines/**/ws/connect**', (ws) => {
    ws.onMessage((raw) => {
      const frame = JSON.parse(String(raw));
      if (frame.type === 'authenticate') {
        ws.send(JSON.stringify({ type: 'connected', session_type: 'person' }));
      } else if (frame.type === 'message') {
        for (const is_final of [false, true]) {
          ws.send(
            JSON.stringify({
              type: 'response',
              session_type: 'person',
              data: { ...answer, is_final },
            }),
          );
        }
        saved = true;
      }
    });
  });
  await page.goto('/home/pipelines?id=pipeline-workbench&tab=config');
  const debug = page.getByRole('region', { name: 'Debug Chat' });
  await expect(debug.getByText('Connected', { exact: true })).toBeVisible();
  await debug.locator('textarea').fill('Calculate 123 + 456 using exec');
  await debug.getByRole('button', { name: 'Send', exact: true }).click();
  const warning = debug.getByText('A tool call failed during this turn.', {
    exact: true,
  });
  await expect(warning).toBeVisible();
  await expect(debug.getByText('579', { exact: true })).toHaveCount(1);
  await page.reload();
  await expect(warning).toBeVisible();
  await expect(debug.getByText('579', { exact: true })).toHaveCount(1);
});
