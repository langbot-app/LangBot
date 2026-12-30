import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

const flow = (page: Page) => page.locator('[data-create-flow]');
const button = (page: Page, name: string) =>
  flow(page).getByRole('button', { name, exact: true });
const createRequest = (page: Page) =>
  page.waitForRequest(
    (request) =>
      request.method() === 'POST' && request.url().endsWith('/api/v1/agents'),
  );

test('chat creation suggests installed defaults, preserves edits on Back and only saves at the end', async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await installLangBotApiMocks(page, { authenticated: true });
  let writes = 0;
  page.on('request', (request) => {
    if (
      request.method() === 'POST' &&
      /\/(agents|workflows)$/.test(request.url())
    )
      writes++;
  });
  await page.goto('/home/agents?id=new');
  await expect(flow(page).getByRole('radio', { name: /^Chat/ })).toBeChecked();
  await expect(flow(page).getByRole('textbox')).toHaveCount(0);
  await expect(page.getByTestId('pipeline-diagram')).toHaveCount(0);
  await button(page, 'Next').click();
  const name = flow(page).getByRole('textbox', { name: 'Name', exact: true });
  await expect(name).toHaveValue('Chat');
  await expect(flow(page).getByRole('combobox')).toContainText('Local Agent');
  await name.fill(' Help desk ');
  await flow(page).locator('summary').click();
  await flow(page)
    .getByRole('textbox', { name: 'Description' })
    .fill('For customers');
  await button(page, 'Back').click();
  await button(page, 'Next').click();
  await expect(name).toHaveValue(' Help desk ');
  expect(writes).toBe(0);
  expect(
    await flow(page).evaluate(
      (section) => section.scrollWidth <= section.clientWidth,
    ),
  ).toBe(true);
  const request = createRequest(page);
  await button(page, 'Create').click();
  expect((await request).postDataJSON()).toMatchObject({
    name: 'Help desk',
    kind: 'pipeline',
    description: 'For customers',
    runner_id: 'plugin:langbot-team/LocalAgent/default',
  });
  await expect(page).toHaveURL(/\/home\/agents\?id=pipeline-1$/);
  expect(writes).toBe(1);
});

test('a direct Agent link preselects a known runner and preserves its defaults without workspace grants', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const id = 'plugin:qa/External/custom';
  await page.route('**/api/v1/agents/_/metadata', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          runner_config: {
            stages: [
              {
                name: 'runner',
                config: [
                  {
                    name: 'id',
                    type: 'select',
                    options: [
                      {
                        name: 'plugin:langbot-team/LocalAgent/default',
                        label: { en_US: 'Local Agent' },
                      },
                      { name: id, label: { en_US: 'External QA' } },
                    ],
                  },
                ],
              },
              {
                name: id,
                config: [{ name: 'temperature', type: 'float', default: 0.4 }],
              },
            ],
          },
        },
      },
    }),
  );
  await page.goto(
    '/home/agents?id=new&kind=agent&runner=' + encodeURIComponent(id),
  );
  await expect(flow(page).getByRole('combobox')).toContainText('External QA');
  const request = createRequest(page);
  await button(page, 'Create').click();
  expect((await request).postDataJSON()).toMatchObject({
    kind: 'agent',
    component_ref: id,
    config: {
      runner: { id },
      runner_config: { [id]: { temperature: 0.4 } },
      allowed_workspace_operations: [],
    },
  });
});

test('a preset chat can retry metadata without losing its name, and a blank workflow needs no runner', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  let attempts = 0;
  let offline = true;
  await page.route('**/api/v1/agents/_/metadata', (route) => {
    attempts++;
    // Development StrictMode can repeat the mount request. Keep the outage
    // in place until the user has seen the failure and can retry.
    if (offline)
      return route.fulfill({
        status: 500,
        json: { code: 500, msg: 'offline' },
      });
    return route.fallback();
  });
  await page.goto('/home/pipelines?id=new');
  await flow(page)
    .getByRole('textbox', { name: 'Name', exact: true })
    .fill('Draft name');
  await expect(button(page, 'Create')).toBeDisabled();
  await expect(button(page, 'Retry')).toBeVisible();
  const initialAttempts = attempts;
  offline = false;
  await button(page, 'Retry').click();
  await expect(button(page, 'Create')).toBeEnabled();
  await expect(
    flow(page).getByRole('textbox', { name: 'Name', exact: true }),
  ).toHaveValue('Draft name');
  await page.goto('/home/workflows?id=new');
  await expect(
    flow(page).getByRole('textbox', { name: 'Name', exact: true }),
  ).toHaveValue('Workflow');
  await expect(flow(page).getByRole('combobox')).toHaveCount(0);
  await expect(button(page, 'Create')).toBeEnabled();
  expect(attempts).toBe(initialAttempts + 1);
});

test('the processor assistant drafts advice about the selected purpose and leaves creation to the user', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
    storage: { 'langbot-assistant-open': 'false' },
  });
  await page.goto('/home/agents?id=new');
  await flow(page)
    .getByRole('radio', { name: /Workflow/ })
    .click();
  await button(page, 'Plan with the assistant').click();
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await expect(assistant.getByRole('textbox')).toHaveValue(/selected Workflow/);
  await expect(
    assistant.getByRole('button', { name: 'Send', exact: true }),
  ).toBeEnabled();
  await expect(
    flow(page).getByRole('radio', { name: /Workflow/ }),
  ).toBeChecked();
});

test('a direct processor link respects viewer permissions and does not expose runner installation', async ({
  page,
}) => {
  const viewer = makeWorkspaceEntry('workspace-viewer', 'Viewer', 'local');
  viewer.permissions = ['resource.view', 'workspace.view'];
  viewer.membership.role = 'viewer';
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [viewer],
  });
  await page.goto('/home/agents?id=new&kind=agent');
  await expect(page).toHaveURL(/\/home\/agents$/);
  await expect(flow(page)).toHaveCount(0);
  await expect(page.locator('#agent-create-form')).toHaveCount(0);
});

test('creating a processor from a bot rule keeps the bot open and selects the new chat', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAdapterEvents: true,
  });
  await page.goto('/home/bots?id=new&manual=1');
  await page
    .getByTestId('adapter-gallery')
    .getByRole('button', { name: /Playwright Adapter/ })
    .click();
  await page.locator('input[name="name"]').fill('Routing bot');
  await page.getByRole('button', { name: 'Create draft', exact: true }).click();
  await expect(page).toHaveURL(/\/home\/bots\?id=bot-1$/);
  await page.getByTestId('open-advanced').click();
  await page.getByRole('button', { name: 'Add behavior' }).click();
  await page.getByRole('menuitem', { name: /^Reply to messages/ }).click();
  const target = page.getByRole('combobox', { name: 'Send to' }).last();
  await target.click();
  await page.getByRole('button', { name: 'Create new processor' }).click();
  const dialog = page.getByRole('dialog', { name: 'Create new processor' });
  await expect(dialog.getByRole('radio')).toHaveCount(2);
  await dialog.getByRole('button', { name: 'Next', exact: true }).click();
  await dialog
    .getByRole('textbox', { name: 'Name', exact: true })
    .fill('Help queue');
  await dialog.getByRole('button', { name: 'Create', exact: true }).click();
  await expect(dialog).not.toBeVisible();
  await expect(target).toContainText('Help queue');
  await expect(page).toHaveURL('/home/bots?id=bot-1&tab=advanced');
});

test('a workspace without an AI engine points to the marketplace before Chat creation', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.route('**/api/v1/agents/_/metadata', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: { runner_config: { name: 'ai', stages: [] }, kinds: [] },
      },
    }),
  );
  await page.goto('/home/agents?id=new&kind=chat');
  const selector = flow(page).getByRole('combobox');
  await expect(selector).toContainText('Browse engines');
  await expect(flow(page).getByText(/No AI engine is available/)).toContainText(
    'LocalAgent',
  );
  await expect(button(page, 'Create')).toBeDisabled();
  await selector.click();
  await expect(page.getByRole('listbox')).toBeVisible();
});
