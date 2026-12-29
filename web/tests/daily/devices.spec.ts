import { expect, test, type Page } from './observed';
import { api, openApp, restartCore } from './stack';

const root = '/api/v1/provider/providers';
const settings = '/home?action=showModelSettings';
const providerName = 'Parcel subscription';
const account = (page: Page) => page.getByTestId('codex-account');
const button = (page: Page, name: string) =>
  page.getByRole('button', { name, exact: true });
const providerPath = (id: string) => root + '/' + id + '/codex';
const status = async (page: Page, id: string) =>
  api(page.request, 'GET', providerPath(id) + '/status');

async function savedProvider(page: Page) {
  const {
    providers,
  }: { providers: { name: string; requester: string; uuid: string }[] } =
    await api(page.request, 'GET', root);
  const matches = providers.filter((p) => p.name === providerName);
  expect(matches).toHaveLength(1);
  expect(matches[0].requester).toBe('openai-codex');
  return matches[0].uuid;
}

async function edit(page: Page, connected: boolean) {
  const id = await savedProvider(page);
  await openApp(page, settings);
  const [read] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(providerPath(id) + '/status')),
    page
      .locator('[data-slot="card"]')
      .filter({ hasText: providerName })
      .locator('button')
      .filter({ has: page.locator('svg.lucide-settings') })
      .click(),
  ]);
  expect(await read.json()).toMatchObject({ code: 0, data: { connected } });
  await expect(account(page).getByRole('status')).toHaveText(
    connected ? 'Connected' : 'Not connected',
  );
  return id;
}

async function requestDevice(page: Page, label: string, expectedCode: string) {
  // The in-memory issuer responds to Core. No external page is opened.
  const [start] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' && r.url().endsWith('/codex/device'),
    ),
    button(page, label).click(),
  ]);
  expect(await start.json()).toMatchObject({
    code: 0,
    data: { user_code: expectedCode },
  });
  await expect(account(page).locator('code')).toHaveText(expectedCode);
  await expect(account(page).getByRole('status')).toHaveText(
    'Waiting for authorization',
  );
}

async function cancelPending(page: Page, id: string, wasConnected: boolean) {
  const rootPath = providerPath(id);
  const pending = await page.waitForResponse(
    (r) => r.url().endsWith(rootPath + '/device/poll'),
    { timeout: 25_000 },
  );
  expect(await pending.json()).toMatchObject({
    code: 0,
    data: { status: 'pending' },
  });
  const [cancelled] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'DELETE' &&
        new URL(r.url()).pathname.startsWith(rootPath + '/device/'),
    ),
    button(page, 'Cancel sign-in').click(),
  ]);
  expect((await cancelled.json()).code).toBe(0);
  await expect(account(page).getByRole('status')).toHaveText(
    wasConnected ? 'Connected' : 'Not connected',
  );
  await expect(account(page).locator('code')).toHaveCount(0);
}

async function connect(page: Page, id: string, label: string) {
  await requestDevice(page, label, 'TEST-0002');
  await expect(account(page).getByRole('status')).toHaveText('Connected', {
    timeout: 25_000,
  });
  const current = await status(page, id);
  expect(current).toMatchObject({
    status: 'connected',
    connected: true,
    expires_at: expect.any(Number),
  });
  expect(await savedProvider(page)).toBe(id);
  return current;
}

test('cancel a pending device request without removing the newly saved subscription provider', async ({
  page,
}) => {
  await openApp(page, settings);
  await button(page, 'Add Provider').click();
  await page.locator('input[name="name"]').fill(providerName);
  await button(page, 'Select Provider Type').click();
  await page.getByRole('button', { name: /OpenAI Codex/ }).click();
  await expect(page.locator('input[name="api_key"]')).toHaveCount(0);
  await requestDevice(page, 'Save and sign in', 'TEST-0001');
  const id = await savedProvider(page);
  await cancelPending(page, id, false);
  expect(await status(page, id)).toEqual({
    status: 'disconnected',
    connected: false,
    expires_at: null,
  });
  await button(page, 'Cancel').click();
  await expect(page.getByText(providerName, { exact: true })).toBeVisible();
  expect(await savedProvider(page)).toBe(id);
});

test('a new device request connects the same saved provider and survives closing its editor', async ({
  page,
}) => {
  const id = await edit(page, false);
  const connected = await connect(page, id, 'Sign in');
  await button(page, 'Done').click();
  await expect(account(page)).toHaveCount(0);
  expect(await status(page, id)).toEqual(connected);
});

test('an existing subscription survives Core restart and cancelling a pending reconnect', async ({
  page,
}) => {
  const id = await savedProvider(page);
  const before = await status(page, id);
  expect(before.connected).toBe(true);
  await restartCore();
  expect(await edit(page, true)).toBe(id);
  expect(await status(page, id)).toEqual(before);
  await requestDevice(page, 'Reconnect', 'TEST-0001');
  await cancelPending(page, id, true);
  expect(await status(page, id)).toEqual(before);
});

test('reconnect updates the subscription and only an explicit disconnect clears it', async ({
  page,
}) => {
  const id = await edit(page, true);
  const before = await status(page, id);
  const current = await connect(page, id, 'Reconnect');
  expect(current.expires_at).toBeGreaterThan(before.expires_at);
  await button(page, 'Disconnect').click();
  await account(page)
    .getByRole('button', { name: 'Cancel', exact: true })
    .click();
  expect(await status(page, id)).toEqual(current);
  await button(page, 'Disconnect').click();
  const [removed] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'DELETE' &&
        r.url().endsWith(providerPath(id) + '/auth'),
    ),
    button(page, 'Confirm disconnect').click(),
  ]);
  expect((await removed.json()).code).toBe(0);
  await expect(account(page).getByRole('status')).toHaveText('Not connected');
  await button(page, 'Cancel').click();
  expect(await edit(page, false)).toBe(id);
  expect(await status(page, id)).toEqual({
    status: 'disconnected',
    connected: false,
    expires_at: null,
  });
});
