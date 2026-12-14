import { expect, Page, test } from '@playwright/test';

import { installLangBotApiMocks } from './fixtures/langbot-api';

const ok = (data: unknown) =>
  JSON.stringify({ code: 0, message: 'ok', data, timestamp: Date.now() });

/** A fresh workspace: the quick start has not been finished or skipped. */
async function freshWorkspace(page: Page) {
  let wizardStatus = 'none';
  const endings: string[] = [];
  await page.route('**/api/v1/system/info', async (route) => {
    await route.fulfill({
      contentType: 'application/json',
      body: ok({
        version: 'frontend-smoke',
        edition: 'community',
        wizard_status: wizardStatus,
        wizard_progress: null,
        cloud_service_url: 'https://space.langbot.app',
        enable_marketplace: true,
      }),
    });
  });
  await page.route('**/api/v1/system/wizard/completed', async (route) => {
    const { status } = route.request().postDataJSON() as { status: string };
    endings.push(status);
    wizardStatus = status;
    await route.fulfill({ contentType: 'application/json', body: ok({}) });
  });
  return endings;
}

test('the platform step hands the setup to the workspace assistant', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  const endings = await freshWorkspace(page);

  await page.goto('/wizard');
  await expect(
    page.getByRole('heading', { name: 'Select a Platform' }),
  ).toBeVisible();
  const hint = page.getByTestId('wizard-assistant-hint');
  await expect(hint).toBeVisible();
  await hint.getByRole('button', { name: 'Set up with the assistant' }).click();

  await expect(page).toHaveURL(/\/home\/bots$/);
  expect(endings).toEqual(['skipped']);
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await expect(assistant.getByRole('textbox')).toHaveValue(
    /^I'm new to LangBot and want to connect a chat bot\./,
  );

  // The request is handed over once, not on every visit.
  await page.reload();
  await expect(
    page
      .getByRole('dialog', { name: 'Workspace assistant' })
      .getByRole('textbox'),
  ).not.toHaveValue(/I'm new to LangBot/);
});

test('the assistant shortcut stays hidden without a tool-calling model', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await freshWorkspace(page);
  await page.route('**/api/v1/provider/models/llm', async (route) => {
    await route.fulfill({
      contentType: 'application/json',
      body: ok({
        models: [
          {
            uuid: 'llm-plain',
            name: 'Plain Model',
            provider_uuid: 'provider-plain',
            provider: {
              uuid: 'provider-plain',
              name: 'Plain Provider',
              requester: 'mock-provider',
            },
            abilities: [],
          },
        ],
      }),
    });
  });

  const models = page.waitForResponse('**/api/v1/provider/models/llm');
  await page.goto('/wizard');
  await expect(
    page.getByRole('heading', { name: 'Select a Platform' }),
  ).toBeVisible();
  await models;
  await expect(page.getByTestId('wizard-assistant-hint')).toHaveCount(0);
});
