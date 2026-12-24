import { expect, Page, test } from '@playwright/test';

import {
  installLangBotApiMocks,
  onboardingScenarios,
} from './fixtures/langbot-api';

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

test('the assistant helps customize the connected bot only after setup', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  const endings = await freshWorkspace(page);
  await page.goto('/wizard');
  await expect(
    page.getByTestId('wizard-scenario-personal-agent'),
  ).toBeVisible();
  await expect(page.getByTestId('wizard-assistant-hint')).toHaveCount(0);
  await expect(page.getByTestId('wizard-next-assistant')).toHaveCount(0);
  await scenarioDraft(page, 'companion', 5, endings);
  await page.reload();
  await page.getByTestId('wizard-next-assistant').click();
  await expect(page).toHaveURL(/\/home\/bots\?id=bot-1$/);
  expect(endings).toEqual(['completed']);
  const textbox = page
    .getByRole('dialog', { name: 'Workspace assistant' })
    .getByRole('textbox');
  await expect(textbox).toHaveValue(/I just connected my bot .*bot-1/);
  await page.reload();
  await expect(textbox).not.toHaveValue(/I just connected my bot/);
});

test('the assistant shortcut stays hidden without a tool-calling model', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await scenarioDraft(page, 'companion', 5);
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
    page.getByRole('button', { name: 'Back to Workbench' }),
  ).toBeVisible();
  await models;
  await expect(page.getByTestId('wizard-next-assistant')).toHaveCount(0);
});

/** Resume a scenario draft at ``step`` for the fixture bot and processor. */
async function scenarioDraft(
  page: Page,
  scenario: string,
  step: number,
  endings: string[] = [],
) {
  const saved: Record<string, unknown>[] = [];
  await page.route('**/api/v1/system/info', async (route) => {
    if (endings.length) return route.fallback();
    await route.fulfill({
      contentType: 'application/json',
      body: ok({
        version: 'frontend-smoke',
        edition: 'community',
        wizard_status: 'none',
        cloud_service_url: 'https://space.langbot.app',
        enable_marketplace: true,
        wizard_progress: {
          flow: 'scenarios',
          step,
          selected_scenario: scenario,
          scenario_answers: { answers: {} },
          created_bot_uuid: 'bot-1',
          created_pipeline_uuid: 'pipeline-1',
          selected_adapter: 'test',
          bot_saved: true,
          message_received: true,
          selected_runner: null,
        },
      }),
    });
  });
  await page.route('**/api/v1/system/wizard/progress', async (route) => {
    saved.push(route.request().postDataJSON());
    await route.fulfill({ contentType: 'application/json', body: ok({}) });
  });
  return saved;
}

test('exploring opens the workbench without creating resources', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const endings = await freshWorkspace(page);
  const created: string[] = [];
  page.on('request', (r) => {
    if (
      r.method() === 'POST' &&
      /\/(platform\/bots|pipelines|agents)$/.test(r.url())
    )
      created.push(r.url());
  });
  await page.goto('/wizard');
  for (const id of [
    'personal-agent',
    'companion',
    'team-assistant',
    'customer-service',
    'external',
    'explore',
  ])
    await expect(page.getByTestId(`wizard-scenario-${id}`)).toBeVisible();
  await expect(page.getByTestId('wizard-scenario-custom')).toHaveCount(0);
  const next = page.getByRole('button', { name: 'Next' });
  await expect(next).toBeDisabled();
  await page.getByTestId('wizard-scenario-explore').click();
  await next.click();
  await expect(page).toHaveURL(/\/home(\/.*)?$/);
  expect(endings).toEqual(['skipped']);
  expect(created).toEqual([]);
});

test('scenario presets offer only the built-in agent', async ({ page }) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await scenarioDraft(page, 'companion', 3);
  await page.goto('/wizard');
  await expect(
    page.getByRole('radio', { name: 'Use My Own Model', exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole('radio', { name: 'Connect an External Agent' }),
  ).toHaveCount(0);
});

test('a personal agent binds its owner and keeps the returned processor', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const saved = await scenarioDraft(page, 'personal-agent', 4);
  await page.route('**/api/v1/monitoring/session-candidates**', (route) =>
    route.fulfill({
      contentType: 'application/json',
      body: ok({
        candidates: [
          {
            bot_uuid: 'bot-1',
            bot_name: 'Bot',
            platform: 'test',
            session: 'person_owner-1',
            type: 'person',
            id: 'owner-1',
            display_name: 'Owner',
            last_sender_name: 'Owner',
            last_active: null,
            message_count: 1,
          },
        ],
        total: 1,
        limit: 200,
        offset: 0,
      }),
    }),
  );
  const previews: Record<string, unknown>[] = [];
  const text = (en: string) => ({ en_US: en, zh_Hans: en });
  await page.route(
    '**/api/v1/onboarding/scenarios/*/preview',
    async (route) => {
      previews.push(route.request().postDataJSON());
      await route.fulfill({
        contentType: 'application/json',
        body: ok({
          summary: [
            {
              kind: 'dangerous',
              label: text('Personal agent'),
              detail: text('Allows 2 high-risk operations: Delete Bot'),
            },
            {
              kind: 'owner',
              label: text('Personal agent'),
              detail: text('Only person_owner-1 can chat.'),
            },
          ],
          warnings: [text('Sandbox unavailable.')],
          pipeline_config: {},
          extensions_preferences: { workspace_operations: ['bot.delete'] },
          message_policy: {},
          pipeline_will_be_created: true,
        }),
      });
    },
  );
  let applied: Record<string, unknown> | null = null;
  await page.route('**/api/v1/onboarding/scenarios/*/apply', async (route) => {
    applied = route.request().postDataJSON();
    await route.fulfill({
      contentType: 'application/json',
      body: ok({
        pipeline_uuid: 'pipeline-personal',
        bot_uuid: 'bot-1',
        pipeline_created: true,
        summary: [
          {
            kind: 'owner',
            label: text('Personal agent'),
            detail: text('Only person_owner-1 can chat.'),
          },
        ],
      }),
    });
  });

  await page.goto('/wizard');
  await expect(
    page.getByRole('heading', { name: 'Set up Personal agent' }),
  ).toBeVisible();
  const preview = page.getByTestId('wizard-scenario-preview');
  await expect(preview).toContainText('Allows 2 high-risk operations');
  await expect(preview).toContainText('Sandbox unavailable.');
  expect(previews.at(-1)).toMatchObject({
    bot_uuid: 'bot-1',
    pipeline_uuid: 'pipeline-1',
    owner_session_id: 'person_owner-1',
  });

  // High-risk operations need an explicit acknowledgement.
  const apply = page.getByTestId('wizard-scenario-apply');
  await expect(apply).toBeDisabled();
  await page
    .getByTestId('wizard-scenario-acknowledge')
    .getByRole('checkbox')
    .click();
  await apply.click();

  const done = page.getByTestId('wizard-done-summary');
  await expect(done).toContainText('Only you');
  await expect(done).toContainText('Allows 2 high-risk operations');
  expect(applied).toMatchObject({
    pipeline_uuid: 'pipeline-1',
    owner_session_id: 'person_owner-1',
  });
  // Later steps and a refresh use the dedicated copy, not the source.
  expect(saved.at(-1)).toMatchObject({
    step: 5,
    flow: 'scenarios',
    created_pipeline_uuid: 'pipeline-personal',
    scenario_answers: { applied: true, owner_session_id: 'person_owner-1' },
  });
});

test('a scenario the wizard has never seen renders from its flags', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const text = (en: string) => ({ en_US: en, zh_Hans: en });
  const unknown = {
    id: 'qa-new-scenario',
    order: 9,
    label: text('Night shift'),
    description: text('Answers while the team is away.'),
    highlights: [text('Replies in chosen groups only.')],
    chat_types: ['person', 'group'],
    requires: {
      owner_binding: false,
      knowledge_base: 'optional',
      group_allowlist: true,
    },
    questions: [
      {
        key: 'hours',
        type: 'text',
        required: true,
        label: text('Office hours'),
      },
    ],
    capabilities: { box: false, web_search: false, langbot_models: true },
  };
  await page.route('**/api/v1/onboarding/scenarios', async (route) => {
    await route.fulfill({
      contentType: 'application/json',
      body: ok({ scenarios: [...onboardingScenarios(), unknown] }),
    });
  });
  await page.route(
    '**/api/v1/onboarding/scenarios/qa-new-scenario/preview',
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: ok({
          summary: [],
          warnings: [],
          pipeline_config: {},
          extensions_preferences: { workspace_operations: [] },
          message_policy: {
            trigger: { 'group-respond-rules': { at: true, prefix: [] } },
          },
          pipeline_will_be_created: false,
        }),
      });
    },
  );
  await scenarioDraft(page, 'qa-new-scenario', 4);
  await page.goto('/wizard');
  // Its question, the group allowlist it declares and the profile card.
  await page.getByLabel('Office hours').fill('9-18');
  await expect(page.getByText('Add group')).toBeVisible();
  const profile = page.getByTestId('wizard-bot-profile');
  await expect(profile).toContainText('Night shift');
  await expect(profile).toContainText('Everyone');
});
