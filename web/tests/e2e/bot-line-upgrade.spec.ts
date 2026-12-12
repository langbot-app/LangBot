import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

const botPath = '**/api/v1/platform/bots/line-bot';
const botUrl = '/home/bots?id=line-bot';
const updatedAt = '2026-12-10T06:10:12.348230';
const webhookUrl = 'https://example.test/bots/line-bot/webhook';
const legacyAdapter = {
  name: 'LINE',
  label: { en_US: 'LINE (Legacy)' },
  description: { en_US: 'Receives LINE messages over a webhook.' },
  spec: {
    categories: ['global'],
    legacy: true,
    config: [
      {
        name: 'webhook_url',
        label: { en_US: 'Webhook Callback URL' },
        type: 'webhook-url',
        default: '',
      },
      {
        name: 'channel_access_token',
        label: { en_US: 'Channel Access Token' },
        type: 'string',
        default: '',
        required: true,
      },
      {
        name: 'channel_secret',
        label: { en_US: 'Channel Secret' },
        type: 'string',
        default: '',
        required: true,
      },
    ],
  },
};
const eventAdapter = {
  ...legacyAdapter,
  name: 'line-omni',
  label: { en_US: 'LINE' },
  spec: {
    ...legacyAdapter.spec,
    legacy: false,
    supported_events: ['message.received'],
  },
};

async function setup(page: Page, canManage = true) {
  const workspace = makeWorkspaceEntry(
    'line-workspace',
    'LINE Workspace',
    'local',
  );
  if (!canManage) {
    workspace.permissions = ['workspace.view', 'resource.view'];
  }
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [workspace],
  });
  const bot = {
    uuid: 'line-bot',
    name: 'My LINE bot',
    description: '',
    enable: false,
    adapter: 'LINE',
    adapter_config: {
      channel_access_token: 'fixture-token',
      channel_secret: 'fixture-secret',
    },
    adapter_runtime_values: { webhook_full_url: webhookUrl },
    updated_at: updatedAt,
  };

  await page.route('**/api/v1/platform/adapters', (route) =>
    route.fulfill({
      json: { code: 0, data: { adapters: [eventAdapter, legacyAdapter] } },
    }),
  );
  for (const adapter of [eventAdapter, legacyAdapter]) {
    await page.route('**/api/v1/platform/adapters/' + adapter.name, (route) =>
      route.fulfill({ json: { code: 0, data: { adapter } } }),
    );
  }
  await page.route(botPath, (route) =>
    route.fulfill({ json: { code: 0, data: { bot } } }),
  );
  await page.route('**/api/v1/platform/bots/_/upgrade-checks', (route) =>
    route.fulfill({ json: { code: 0, data: { items: [] } } }),
  );

  return bot;
}

test('a saved LINE bot can upgrade in a Workspace without historical upgrade checks', async ({
  page,
}) => {
  const bot = await setup(page);
  const submitted: { method: string; body: unknown; workspace?: string }[] = [];
  let finishRequest!: () => void;
  const pendingResponse = new Promise<void>((resolve) => {
    finishRequest = resolve;
  });
  await page.route(botPath + '/upgrade-line', async (route) => {
    const request = route.request();
    submitted.push({
      method: request.method(),
      body: request.postDataJSON(),
      workspace: request.headers()['x-workspace-id'],
    });
    await pendingResponse;
    bot.adapter = 'line-omni';
    await route.fulfill({
      json: {
        code: 0,
        data: {
          status: 'upgraded',
          uuid: bot.uuid,
          adapter: bot.adapter,
          enabled: bot.enable,
        },
      },
    });
  });

  await page.goto(botUrl);
  const upgrade = page.getByRole('button', { name: 'Upgrade LINE adapter' });
  await expect(upgrade).toBeVisible();
  await expect(page.getByTestId('upgrade-checks-banner')).toHaveCount(0);
  await expect(
    page.getByRole('switch', { name: 'Enable', exact: true }),
  ).not.toBeChecked();
  await expect(
    page.locator('input[readonly][value="' + webhookUrl + '"]'),
  ).toBeVisible();

  await upgrade.click();
  const dialog = page.getByRole('alertdialog', {
    name: 'Upgrade LINE adapter',
  });
  await expect(dialog).toContainText('saved credentials');
  await expect(dialog).toContainText('may retain model context');
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toHaveCount(0);
  expect(submitted).toEqual([]);

  await upgrade.click();
  const confirm = dialog.getByRole('button', {
    name: 'Upgrade to event-driven LINE',
  });
  await confirm.click();
  try {
    await expect(confirm).toBeDisabled();
    await expect(dialog.getByRole('button', { name: 'Cancel' })).toBeDisabled();
  } finally {
    finishRequest();
  }
  await expect(
    page.getByText('LINE adapter upgraded', { exact: true }),
  ).toBeVisible();
  await expect(page).toHaveURL(/id=line-bot$/);
  await expect(upgrade).toHaveCount(0);
  await expect(
    page.getByRole('combobox').filter({ hasText: /^LINE$/ }),
  ).toBeVisible();
  await expect(
    page.getByRole('switch', { name: 'Enable', exact: true }),
  ).not.toBeChecked();
  await expect(
    page.locator('input[readonly][value="' + webhookUrl + '"]'),
  ).toBeVisible();
  expect(submitted).toEqual([
    {
      method: 'POST',
      body: { expected_updated_at: updatedAt },
      workspace: 'line-workspace',
    },
  ]);
});

test('unsaved edits block upgrade and ordinary saves check their saved adapter', async ({
  page,
}) => {
  const bot = await setup(page);
  const saved: Record<string, unknown>[] = [];
  await page.route(botPath, (route) => {
    if (route.request().method() !== 'PUT') return route.fallback();
    const payload = route.request().postDataJSON();
    saved.push(payload);
    Object.assign(bot, payload);
    return route.fulfill({ json: { code: 0, data: {} } });
  });
  await page.goto(botUrl);
  const token = page.locator('input[name="channel_access_token"]');
  await token.fill('unsaved-token');
  await page.getByRole('button', { name: 'Upgrade LINE adapter' }).click();
  const dialog = page.getByRole('alertdialog');
  await expect(dialog).toContainText(
    'Save or discard your changes before upgrading.',
  );
  await expect(
    dialog.getByRole('button', { name: 'Upgrade to event-driven LINE' }),
  ).toBeDisabled();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(token).toHaveValue('unsaved-token');

  await page
    .locator('[data-guide="bot-adapter"]')
    .getByRole('combobox')
    .click();
  await page.getByRole('option', { name: 'LINE', exact: true }).click();
  await expect(token).toHaveValue('');
  await token.fill('new-fixture-token');
  await page.locator('input[name="channel_secret"]').fill('new-fixture-secret');
  await page.getByRole('button', { name: /^Save and enable$/i }).click();
  await expect(
    page.getByRole('button', { name: 'Upgrade LINE adapter' }),
  ).toHaveCount(0);
  expect(saved[0]).toMatchObject({
    adapter: 'line-omni',
    expected_adapter: 'LINE',
    expected_updated_at: updatedAt,
  });

  await token.fill('updated-token');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => saved.length).toBe(2);
  expect(saved[1]).toMatchObject({ expected_adapter: 'line-omni' });
});

test('upgrade confirmation uses the revision of the settings rendered by the editor', async ({
  page,
}) => {
  const bot = await setup(page);
  let reads = 0;
  await page.route(botPath, (route) => {
    if (route.request().method() === 'GET' && ++reads === 2) {
      bot.adapter_config.channel_access_token = 'later-form-token';
      bot.updated_at = '2026-12-10T06:10:15.100200';
    }
    return route.fallback();
  });
  const submitted: unknown[] = [];
  await page.route(botPath + '/upgrade-line', (route) => {
    submitted.push(route.request().postDataJSON());
    bot.adapter = 'line-omni';
    return route.fulfill({
      json: {
        code: 0,
        data: {
          status: 'upgraded',
          uuid: bot.uuid,
          adapter: bot.adapter,
          enabled: bot.enable,
        },
      },
    });
  });
  await page.goto(botUrl);
  await expect(page.locator('input[name="channel_access_token"]')).toHaveValue(
    'later-form-token',
  );
  await page.getByRole('button', { name: 'Upgrade LINE adapter' }).click();
  await page
    .getByRole('button', { name: 'Upgrade to event-driven LINE' })
    .click();
  await expect(
    page.getByText('LINE adapter upgraded', { exact: true }),
  ).toBeVisible();
  expect(submitted).toEqual([{ expected_updated_at: bot.updated_at }]);
});

test('a stale confirmation displays the conflict and leaves the legacy editor in place', async ({
  page,
}) => {
  await setup(page);
  await page.route(botPath + '/upgrade-line', (route) =>
    route.fulfill({
      status: 409,
      json: {
        code: 'bot_changed',
        msg: 'The bot changed. Reload the page before upgrading.',
      },
    }),
  );

  await page.goto(botUrl);
  const upgrade = page.getByRole('button', { name: 'Upgrade LINE adapter' });
  await upgrade.click();
  const dialog = page.getByRole('alertdialog');
  await dialog
    .getByRole('button', { name: 'Upgrade to event-driven LINE' })
    .click();
  await expect(
    page.getByText('The bot changed. Reload the page before upgrading.'),
  ).toBeVisible();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(upgrade).toBeVisible();
  await expect(page.locator('input[name="channel_access_token"]')).toHaveValue(
    'fixture-token',
  );
});

const afterRollback = '2026-12-10T06:10:13.100200';
const rollbackResponse = (runtimeRestored = true) => ({
  status: 503,
  json: {
    code: 'line_upgrade_failed',
    msg: runtimeRestored
      ? 'LINE upgrade failed. The previous settings and runtime state were restored.'
      : 'LINE upgrade failed. The previous settings were restored, but runtime recovery failed.',
    data: { configuration_restored: true, runtime_restored: runtimeRestored },
  },
});

for (const { title, runtimeRestored, concurrentEdit } of [
  {
    title:
      'a rolled-back upgrade refreshes the saved revision before confirming again',
    runtimeRestored: true,
    concurrentEdit: false,
  },
  {
    title:
      'a failed runtime recovery still refreshes the saved revision for retry',
    runtimeRestored: false,
    concurrentEdit: false,
  },
  {
    title:
      'a concurrent change after rollback reloads the form and requires a new confirmation',
    runtimeRestored: true,
    concurrentEdit: true,
  },
]) {
  test(title, async ({ page }) => {
    const bot = await setup(page);
    bot.enable = true;
    const rollback = rollbackResponse(runtimeRestored);
    const submitted: unknown[] = [];
    let refreshStarted = false;
    let finishRefresh!: () => void;
    const pendingRefresh = new Promise<void>((resolve) => {
      finishRefresh = resolve;
    });
    await page.route(botPath, async (route) => {
      if (submitted.length === 1 && route.request().method() === 'GET') {
        refreshStarted = true;
        await pendingRefresh;
        if (concurrentEdit) {
          bot.name = 'Saved from another tab';
          bot.adapter_config.channel_access_token = 'rotated-fixture-token';
          bot.updated_at = '2026-12-10T06:10:14.100200';
        }
      }
      await route.fallback();
    });
    await page.route(botPath + '/upgrade-line', (route) => {
      submitted.push(route.request().postDataJSON());
      if (submitted.length === 1) {
        bot.updated_at = afterRollback;
        return route.fulfill(rollback);
      }
      bot.adapter = 'line-omni';
      return route.fulfill({
        json: {
          code: 0,
          data: {
            status: 'upgraded',
            uuid: bot.uuid,
            adapter: bot.adapter,
            enabled: bot.enable,
          },
        },
      });
    });

    await page.goto(botUrl);
    await expect(
      page.locator('input[name="channel_access_token"]'),
    ).toHaveValue('fixture-token');
    await page.getByRole('button', { name: 'Upgrade LINE adapter' }).click();
    const dialog = page.getByRole('alertdialog');
    const confirm = dialog.getByRole('button', {
      name: 'Upgrade to event-driven LINE',
    });
    await confirm.click();
    try {
      await expect(page.getByText(rollback.json.msg)).toBeVisible();
      await expect.poll(() => refreshStarted).toBe(true);
      await expect(confirm).toBeDisabled();
      expect(submitted).toEqual([{ expected_updated_at: updatedAt }]);
    } finally {
      finishRefresh();
    }
    if (concurrentEdit) {
      await expect(dialog).toHaveCount(0);
      await expect(
        page.getByRole('heading', { name: 'Saved from another tab' }),
      ).toBeVisible();
      await expect(
        page.locator('input[name="channel_access_token"]'),
      ).toHaveValue('rotated-fixture-token');
      await expect(
        page.getByText(
          'The saved bot settings changed. Review them before confirming the upgrade again.',
        ),
      ).toBeVisible();
      expect(submitted).toEqual([{ expected_updated_at: updatedAt }]);
      await page.getByRole('button', { name: 'Upgrade LINE adapter' }).click();
    }
    await expect(confirm).toBeEnabled();
    await confirm.click();
    await expect(
      page.getByText('LINE adapter upgraded', { exact: true }),
    ).toBeVisible();
    expect(submitted).toEqual([
      { expected_updated_at: updatedAt },
      { expected_updated_at: bot.updated_at },
    ]);
  });
}

test('refresh failure blocks the stale revision and allows refreshing the settings again', async ({
  page,
}) => {
  const bot = await setup(page);
  const submitted: unknown[] = [];
  let refreshes = 0;
  await page.route(botPath, (route) => {
    if (submitted.length > 0 && route.request().method() === 'GET') {
      refreshes += 1;
      if (refreshes === 1) {
        return route.fulfill({
          status: 503,
          json: { code: 'internal_error' },
        });
      }
    }
    return route.fallback();
  });
  await page.route(botPath + '/upgrade-line', (route) => {
    submitted.push(route.request().postDataJSON());
    bot.updated_at = afterRollback;
    return route.fulfill(rollbackResponse());
  });

  await page.goto(botUrl);
  await expect(page.locator('input[name="channel_access_token"]')).toHaveValue(
    'fixture-token',
  );
  const upgrade = page.getByRole('button', { name: 'Upgrade LINE adapter' });
  await upgrade.click();
  const dialog = page.getByRole('alertdialog');
  const confirm = dialog.getByRole('button', {
    name: 'Upgrade to event-driven LINE',
  });
  await confirm.click();
  await expect(dialog.getByRole('alert')).toContainText(
    'Refresh them before retrying the upgrade.',
  );
  await expect(confirm).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  const configuration = page.getByRole('tab', {
    name: 'Configuration',
    exact: true,
  });
  const logs = page.getByRole('tab', { name: 'Logs', exact: true });
  await configuration.press('ArrowRight');
  await expect(logs).toHaveAttribute('aria-selected', 'true');
  await logs.press('ArrowLeft');
  await expect(configuration).toHaveAttribute('aria-selected', 'true');
  await upgrade.click();
  const refresh = dialog.getByRole('button', { name: 'Refresh', exact: true });
  await refresh.click();
  await expect(confirm).toBeEnabled();
  expect(submitted).toEqual([{ expected_updated_at: updatedAt }]);

  await confirm.click();
  await expect
    .poll(() => submitted)
    .toEqual([
      { expected_updated_at: updatedAt },
      { expected_updated_at: afterRollback },
    ]);
});

test('a stale legacy LINE settings save keeps the edits and surfaces the revision conflict', async ({
  page,
}) => {
  const bot = await setup(page);
  const submitted: Record<string, unknown>[] = [];
  await page.route(botPath, (route) => {
    if (route.request().method() !== 'PUT') return route.fallback();
    submitted.push(route.request().postDataJSON());
    return route.fulfill({
      status: 409,
      json: {
        code: 'bot_changed',
        msg: 'Bot settings changed. Reload the bot and try again.',
      },
    });
  });
  await page.goto(botUrl);
  const token = page.locator('input[name="channel_access_token"]');
  const secret = page.locator('input[name="channel_secret"]');
  await expect(token).toHaveValue('fixture-token');
  await secret.fill('unsaved-secret-edit');
  bot.adapter_config.channel_access_token = 'other-tab-token';
  bot.updated_at = afterRollback;
  await page.getByRole('button', { name: /^Save and enable$/i }).click();
  await expect(
    page.getByText('Bot settings changed. Reload the bot and try again.'),
  ).toBeVisible();
  expect(submitted).toHaveLength(1);
  expect(submitted[0]).toMatchObject({
    expected_adapter: 'LINE',
    expected_updated_at: updatedAt,
    adapter_config: {
      channel_access_token: 'fixture-token',
      channel_secret: 'unsaved-secret-edit',
    },
  });
  await expect(secret).toHaveValue('unsaved-secret-edit');
});

test('same-tab header edits and repeated legacy LINE saves use the current snapshot', async ({
  page,
}) => {
  const bot = await setup(page);
  const writes: { before: string; payload: Record<string, unknown> }[] = [];
  await page.route(botPath, (route) => {
    if (route.request().method() !== 'PUT') return route.fallback();
    const payload = route.request().postDataJSON();
    writes.push({ before: bot.updated_at, payload });
    if (payload.adapter && payload.expected_updated_at !== bot.updated_at) {
      return route.fulfill({
        status: 409,
        json: {
          code: 'bot_changed',
          msg: 'Bot settings changed. Reload the bot and try again.',
        },
      });
    }
    Object.assign(bot, payload, {
      updated_at: '2026-12-10T06:10:' + (12 + writes.length) + '.100200',
    });
    return route.fulfill({ json: { code: 0, data: {} } });
  });
  await page.goto(botUrl);
  const token = page.locator('input[name="channel_access_token"]');
  await expect(token).toHaveValue('fixture-token');
  await token.fill('first-token-edit');
  await page.getByRole('switch', { name: 'Enable', exact: true }).click();
  const save = page.getByRole('button', { name: 'Save', exact: true });
  await expect(save).toBeEnabled();
  await expect(token).toHaveValue('first-token-edit');

  await page.getByRole('button', { name: 'Edit basic information' }).click();
  const info = page.getByRole('dialog').filter({
    has: page.locator('#entity-basic-name'),
  });
  await info.locator('#entity-basic-name').fill('Renamed in this tab');
  await info.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(info).toHaveCount(0);
  await expect(token).toHaveValue('first-token-edit');

  await save.click();
  await expect(save).toBeDisabled();
  await token.fill('second-token-edit');
  await save.click();
  await expect(save).toBeDisabled();
  expect(writes).toHaveLength(4);
  expect(writes[0].payload).toEqual({ enable: true });
  expect(writes[1].payload).toMatchObject({ name: 'Renamed in this tab' });
  expect(writes[2].payload).toMatchObject({
    expected_adapter: 'LINE',
    expected_updated_at: writes[2].before,
    name: 'Renamed in this tab',
    adapter_config: { channel_access_token: 'first-token-edit' },
  });
  expect(writes[3].payload).toMatchObject({
    expected_adapter: 'LINE',
    expected_updated_at: writes[3].before,
    adapter_config: { channel_access_token: 'second-token-edit' },
  });
});

test('a saved legacy LINE update that failed runtime apply can be retried with its new revision', async ({
  page,
}) => {
  const bot = await setup(page);
  bot.enable = true;
  const submitted: Record<string, unknown>[] = [];
  await page.route(botPath, (route) => {
    if (route.request().method() !== 'PUT') return route.fallback();
    const payload = route.request().postDataJSON();
    submitted.push(payload);
    if (payload.expected_updated_at !== bot.updated_at) {
      return route.fulfill({ status: 409, json: { code: 'bot_changed' } });
    }
    Object.assign(bot, payload, { updated_at: afterRollback });
    if (submitted.length === 1) {
      return route.fulfill({
        status: 400,
        json: { code: 'bot_apply_failed', msg: 'Adapter startup failed' },
      });
    }
    return route.fulfill({ json: { code: 0, data: {} } });
  });
  await page.goto(botUrl);
  const token = page.locator('input[name="channel_access_token"]');
  await expect(token).toHaveValue('fixture-token');
  await token.fill('token-to-retry');
  const save = page.getByRole('button', { name: 'Save', exact: true });
  await save.click();
  await expect(page.getByText('Adapter startup failed')).toBeVisible();
  await expect(token).toHaveValue('token-to-retry');
  await expect(save).toBeEnabled();
  await save.click();
  await expect(save).toBeDisabled();
  expect(submitted).toHaveLength(2);
  expect(submitted[1]).toMatchObject({
    expected_adapter: 'LINE',
    expected_updated_at: afterRollback,
    adapter_config: { channel_access_token: 'token-to-retry' },
  });
});

test('the LINE upgrade action is hidden from read-only Workspace members', async ({
  page,
}) => {
  await setup(page, false);
  await page.goto(botUrl);
  await expect(
    page.getByRole('heading', { name: 'My LINE bot' }),
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Upgrade LINE adapter' }),
  ).toHaveCount(0);
});
