import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

const assistantOptions = {
  authenticated: true,
  withAssistant: true,
  storage: { 'langbot-assistant-open': 'false' },
};

function watchTurns(page: Page) {
  const turns: string[] = [];
  page.on('request', (request) => {
    if (request.url().includes('/turn/stream')) turns.push(request.url());
  });
  return turns;
}

for (const status of ['success', 'error']) {
  test(`execution ${status}: offer one diagnosis only where the failure occurred`, async ({
    page,
  }) => {
    const input = 'Private incoming message';
    await installLangBotApiMocks(page, {
      ...assistantOptions,
      monitoringData: {
        messages: [
          {
            id: 'trace-123',
            role: 'user',
            message_content: input,
            timestamp: '2026-07-02T10:00:00Z',
            bot_id: 'bot',
            pipeline_id: 'pipe',
            pipeline_name: 'Private processor',
            status,
          },
        ],
        llmCalls: [
          {
            id: 'call-1',
            message_id: 'trace-123',
            model_name: 'Private model',
            status: 'error',
            error_message: 'Sensitive diagnostic',
          },
          {
            id: 'call-2',
            message_id: 'trace-123',
            model_name: 'Other model',
            status: 'error',
          },
        ],
      },
    });
    const turns = watchTurns(page);
    await page.goto('/home/monitoring');
    const row = page.getByRole('button').filter({ hasText: input });
    await row.click();
    const sheet = page.locator('[data-slot="sheet-content"]');
    const action = sheet.getByTestId('assistant-diagnose');
    const modelCalls = sheet.getByRole('tab', { name: /Model calls/ });
    await expect(modelCalls).toBeVisible();
    await expect(action).toHaveCount(status === 'error' ? 1 : 0);
    await modelCalls.click();
    await expect(sheet.getByText('Sensitive diagnostic')).toBeVisible();
    await expect(action).toHaveCount(1);
    await action.click();
    await expect(sheet).toBeHidden();
    const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
    const draft = assistant.getByRole('textbox');
    await expect(draft).toHaveValue(/pipeline:trace-123/);
    if (status === 'success')
      await expect(draft).toHaveValue(/llm_call:call-1/);
    await expect(draft).not.toHaveValue(/Private|Sensitive/);
    await expect(draft).toBeFocused();
    await draft.press('End');
    await draft.pressSequentially('?');
    await expect(draft).toHaveValue(/\?$/);
    expect(turns).toEqual([]);
    await assistant
      .getByRole('button', {
        name: 'Collapse workspace assistant',
        exact: true,
      })
      .click();
    await expect(assistant).toBeHidden();
    await row.click();
    await expect(modelCalls).toHaveAttribute('aria-selected', 'true');
    await expect(sheet.getByText('Sensitive diagnostic')).toBeVisible();
  });
}

test('debug handoff keeps the unsent reply, excludes private text, and disappears after recovery', async ({
  page,
}) => {
  await installLangBotApiMocks(page, assistantOptions);
  const turns = watchTurns(page);
  const answer = {
    id: 2,
    role: 'assistant',
    content: 'Private reply',
    message_chain: [{ type: 'Plain', text: 'Private reply' }],
    timestamp: '2026-01-02T03:04:05Z',
    is_final: true,
    tool_failed: true,
  };
  await page.route('**/ws/messages/person*', (route) =>
    route.fulfill({
      json: { code: 0, data: { messages: [answer] } },
    }),
  );
  await page.routeWebSocket('**/api/v1/pipelines/**/ws/connect**', (ws) => {
    ws.onMessage((raw) => {
      const frame = JSON.parse(String(raw));
      if (frame.type === 'authenticate')
        ws.send(JSON.stringify({ type: 'connected', session_type: 'person' }));
      if (frame.type === 'message')
        ws.send(
          JSON.stringify({
            type: 'response',
            session_type: 'person',
            data: {
              ...answer,
              id: 3,
              content: 'Recovered',
              message_chain: [{ type: 'Plain', text: 'Recovered' }],
              tool_failed: undefined,
            },
          }),
        );
    });
  });
  await page.goto('/home/pipelines?id=pipeline-workbench&tab=config');
  const debug = page.getByRole('region', { name: 'Debug Chat' });
  await expect(debug.getByText('Connected', { exact: true })).toBeVisible();
  const action = debug.getByTestId('assistant-diagnose');
  const input = debug.locator('textarea');
  await input.fill('Private draft');
  await action.click();
  const draft = page
    .getByRole('dialog', { name: 'Workspace assistant' })
    .getByRole('textbox');
  await expect(draft).toHaveValue(/debug \/ tool_call/);
  await expect(draft).not.toHaveValue(/Private/);
  await expect(input).toHaveValue('Private draft');
  expect(turns).toEqual([]);
  await debug.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(debug.getByText('Recovered', { exact: true })).toBeVisible();
  await expect(action).toHaveCount(0);
});
