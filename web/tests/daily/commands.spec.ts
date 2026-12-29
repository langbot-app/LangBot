import { expect, test, type Page } from './observed';
import { api, openApp, restartCore } from './stack';

const bot = process.env.LANGBOT_COMMANDS_BOT!;
const endpoint = '/api/v1/platform/bots/' + bot;
const sync = '/api/v1/bots/' + bot + '/platform-commands/sync';
const read = async (page: Page) =>
  (await api(page.request, 'GET', endpoint)).bot.platform_command_sync;

async function commands(page: Page) {
  await openApp(page, '/home/bots?id=' + bot + '&section=plugins');
  const panel = page.getByRole('region', { name: 'Register on platform' });
  await expect(panel).toBeVisible({ timeout: 15_000 });
  return panel;
}

test('retry a rejected Telegram menu and publish just the selected command through the SDK', async ({
  page,
}) => {
  const panel = await commands(page);
  await expect(panel.getByRole('alert')).toContainText(
    'Synchronization failed',
  );
  await expect(
    panel.getByRole('checkbox', { name: '/whoami', exact: true }),
  ).toBeChecked();
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) => r.request().method() === 'POST' && r.url().endsWith(sync),
    ),
    panel.getByRole('button', { name: 'Sync now' }).click(),
  ]);
  const body = await response.json();
  expect(body.code).toBe(0);
  expect(body.data.skipped).not.toBe(true);
  expect(body.data.error).toBeNull();
  expect(body.data.synced_at).toBeTruthy();
  await expect(panel.getByRole('alert')).toHaveCount(0);
  await expect(panel.getByRole('status')).toContainText(body.data.synced_at);
  expect((await read(page)).synced_at).toBe(body.data.synced_at);
});

test('unsaved Telegram menu edits block synchronization and disappear on refresh', async ({
  page,
}) => {
  const panel = await commands(page);
  const before = await read(page);
  const requests: string[] = [];
  page.on('request', (r) => {
    if (r.url().endsWith(sync)) requests.push(r.method());
  });
  const selection = panel.getByRole('checkbox', {
    name: '/whoami',
    exact: true,
  });
  await selection.click();
  await expect(selection).not.toBeChecked();
  await expect(panel.getByRole('button', { name: 'Sync now' })).toBeDisabled();
  await expect(panel.getByRole('status')).toContainText(
    'Save bot settings before synchronizing',
  );
  await page.reload();
  await expect(selection).toBeChecked();
  await expect(panel.getByRole('status')).toContainText(before.synced_at);
  expect(requests).toEqual([]);
  expect(await read(page)).toEqual(before);
});

test('an unchanged Telegram menu survives restart without a second registration', async ({
  page,
}) => {
  const before = await read(page);
  await restartCore();
  const panel = await commands(page);
  await expect(panel.getByRole('status')).toContainText(before.synced_at);
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) => r.request().method() === 'POST' && r.url().endsWith(sync),
    ),
    panel.getByRole('button', { name: 'Sync now' }).click(),
  ]);
  expect(await response.json()).toMatchObject({
    code: 0,
    data: { skipped: true, synced_at: before.synced_at },
  });
  expect(await read(page)).toEqual(before);
});
