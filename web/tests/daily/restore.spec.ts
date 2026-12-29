import { expect, test, type Page } from './observed';
import type { ApiRespPlugins } from '@/app/infra/entities/api';
import { api, apiUrl, openApp, restartCore } from './stack';

const plugins = '/api/v1/plugins';
const desk = 'e2e/DeliveryDesk';
const faq = 'RockChinQ/FAQManager';
const idle = plugins + '/tombstone';
const installed = '/home/extensions';
const detail = installed + '?id=' + encodeURIComponent(desk);
const summary = (page: Page) => page.getByTestId('plugin-tombstone-summary');

async function states(page: Page) {
  const result: ApiRespPlugins = await api(page.request, 'GET', plugins);
  return Object.fromEntries(
    result.plugins.map((plugin) => {
      const { author, name } = plugin.manifest.manifest.metadata;
      return [author + '/' + name, plugin.status];
    }),
  );
}

async function restore(page: Page, testId: string, path: string) {
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' && new URL(r.url()).pathname === path,
    ),
    page.getByTestId(testId).click(),
  ]);
  const result = await response.json();
  expect(result.code).toBe(0);
  const task = '/api/v1/system/tasks/' + result.data.task_id;
  await expect
    .poll(async () => (await api(page.request, 'GET', task)).runtime, {
      timeout: 45_000,
    })
    .toMatchObject({ done: true, exception: null });
}

test('navigate from the idle notice to two unloaded plugins after a Core restart', async ({
  page,
}) => {
  // The fixture has recreated an earlier sweep in the disposable database.
  // Restart before any UI reads so a live worker cannot satisfy the assertions.
  await restartCore();
  await openApp(page, '/home');
  const banner = page.getByTestId('plugin-tombstone-banner');
  await expect(banner).toContainText(
    '2 plugins were unloaded due to inactivity',
  );
  await expect(banner).toContainText('3 days without messages');
  await banner.getByRole('button', { name: 'Go to restore' }).click();
  await expect(page).toHaveURL(installed);
  await expect(summary(page)).toContainText('2 plugins were unloaded');
  await expect(banner).toHaveCount(0);
  await expect(page.getByTestId('plugin-tombstoned-badge')).toHaveCount(2);
  await expect(page.getByTestId('plugin-idle-policy-notice')).toContainText(
    '3 idle days',
  );
  expect(await states(page)).toMatchObject({
    [desk]: 'tombstoned',
    [faq]: 'tombstoned',
    'e2e/agent-runner-qa': 'initialized',
  });
});

test('dismiss the idle banner without reinstalling plugins or losing the recovery actions', async ({
  page,
  request,
}) => {
  await openApp(page, '/home');
  const banner = page.getByTestId('plugin-tombstone-banner');
  const [dismissed] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' && r.url().endsWith(idle + '/dismiss'),
    ),
    banner.getByRole('button', { name: 'Dismiss' }).click(),
  ]);
  expect(await dismissed.json()).toMatchObject({
    code: 0,
    data: { notice_at: null },
  });
  await page.reload();
  await expect(page.getByRole('button', { name: 'Dashboard' })).toBeVisible();
  expect(await api(request, 'GET', idle)).toMatchObject({
    notice_at: null,
    policy: { idle_tombstone_days: 3 },
  });
  await expect(banner).toHaveCount(0);
  await page.goto(installed);
  await expect(summary(page)).toContainText('2 plugins were unloaded');
  await expect(page.getByTestId('plugin-tombstone-restore-all')).toBeEnabled();
  expect(await states(page)).toMatchObject({
    [desk]: 'tombstoned',
    [faq]: 'tombstoned',
  });
});

test('reinstall only Delivery Desk and deliver a parcel with its saved configuration', async ({
  page,
  request,
}) => {
  await openApp(page, detail);
  const panel = page.getByTestId('plugin-tombstoned-panel');
  await expect(panel).toContainText('No messages received for 3 days');
  await expect(page.locator('input[name="depot"]')).toHaveCount(0);
  await expect(page.getByTestId('plugin-webhooks')).toHaveCount(0);
  await restore(
    page,
    'plugin-tombstone-restore',
    plugins + '/' + desk + '/restore',
  );
  expect(await states(page)).toMatchObject({
    [desk]: 'initialized',
    [faq]: 'tombstoned',
  });
  await page.reload();
  await expect(page.locator('input[name="depot"]')).toHaveValue('Gate 17');
  await expect(panel).toHaveCount(0);
  const address = page
    .getByTestId('plugin-webhooks')
    .locator('input[readonly]')
    .first();
  const path =
    '/plugins/webhooks/' + process.env.LANGBOT_RESTORE_DESK + '/parcel';
  await expect(address).toBeVisible();
  expect(new URL(await address.inputValue()).pathname).toBe(path);
  const delivery = await request.post(apiUrl + path + '/restore', {
    data: { order: 'A-16' },
  });
  expect(delivery.status()).toBe(200);
  expect(await delivery.json()).toMatchObject({
    depot: 'Gate 17',
    attached: false,
  });
});

test('inspect the restored local package and close its marketplace preview without an upload', async ({
  page,
  request,
}) => {
  const path = plugins + '/' + desk + '/space-upload';
  const writes: string[] = [];
  page.on('request', (req) => {
    if (req.method() !== 'GET' && new URL(req.url()).pathname.startsWith(path))
      writes.push(req.method());
  });
  await openApp(page, detail);
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(path + '/config')),
    page
      .getByRole('button', { name: 'Upload to Extension Market', exact: true })
      .click(),
  ]);
  expect(await response.json()).toMatchObject({
    code: 0,
    data: {
      source: 'local',
      debug: false,
      shareable: true,
      space_connected: false,
      metadata: { author: 'e2e', name: 'DeliveryDesk', version: '0.1.0' },
    },
  });
  const dialog = page.getByRole('dialog', {
    name: 'Upload plugin to Extension Market',
  });
  await expect(dialog).toContainText('e2e/DeliveryDesk');
  await expect(
    dialog.getByRole('button', { name: 'Connect LangBot Account' }),
  ).toBeVisible();
  await expect(
    dialog.getByRole('button', { name: 'Confirm & Upload' }),
  ).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(writes).toEqual([]);
  expect(
    (await api(request, 'GET', plugins + '/' + desk + '/config')).config.depot,
  ).toBe('Gate 17');
});

test('restore the remaining FAQ installation and recover its original entry in the plugin page', async ({
  page,
  request,
}) => {
  await openApp(page, installed);
  await expect(summary(page)).toContainText('1 plugin was unloaded');
  await restore(page, 'plugin-tombstone-restore-all', idle + '/restore-all');
  await expect(summary(page)).toHaveCount(0, { timeout: 15_000 });
  expect(await states(page)).toMatchObject({
    [desk]: 'initialized',
    [faq]: 'initialized',
  });
  expect(
    (await api(request, 'GET', plugins + '/' + faq + '/permissions'))
      .installation_uuid,
  ).toBe(process.env.LANGBOT_RESTORE_FAQ);
  await page.goto(
    '/home/plugin-pages?id=' + encodeURIComponent(faq + '/manager'),
  );
  const frame = page.frameLocator('iframe[title^="RockChinQ/FAQManager"]');
  await expect(
    frame
      .locator('.entry')
      .filter({ hasText: 'Parcel collection' })
      .locator('.entry-a'),
  ).toHaveText('Window 42', { timeout: 20_000 });
  await page.goto(installed);
  await expect(page.getByTestId('plugin-idle-policy-notice')).toBeVisible();
  await expect(page.getByTestId('plugin-tombstoned-badge')).toHaveCount(0);
  await expect(summary(page)).toHaveCount(0);
});
