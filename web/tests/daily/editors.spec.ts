import { expect, test, type Page } from './observed';
import { api, apiUrl, openApp, restartCore } from './stack';

const path = '/api/v1/plugins/e2e/DeliveryDesk/config';
const url = '/home/extensions?id=e2e%2FDeliveryDesk';
const depot = (page: Page) => page.locator('input[name="depot"]');
const saved = async (page: Page) =>
  (await api(page.request, 'GET', path)).config.depot;

async function editTogether(owner: Page, developer: Page, email: string) {
  const { workspace } = await api(
    owner.request,
    'GET',
    '/api/v1/workspaces/current',
  );
  const invitation = await api(
    owner.request,
    'POST',
    `/api/v1/workspaces/${workspace.uuid}/invitations`,
    { email, role: 'developer' },
  );
  const password = crypto.randomUUID();
  await developer.addInitScript(() => {
    localStorage.setItem('langbot_language', 'en-US');
    localStorage.setItem('langbot_sidebar_guide_v1', 'completed');
    localStorage.setItem('langbot_pipeline_setup_guide_v1', 'completed');
  });
  await developer.goto('/invitations/accept#token=' + invitation.token);
  await developer.locator('#invite-email').fill(email);
  await developer.locator('#invite-password').fill(password);
  await developer.locator('#invite-password-confirm').fill(password);
  await developer
    .getByRole('button', { name: 'Create account and accept' })
    .click();
  await expect(developer).toHaveURL(/\/login\?invitation=1$/);
  await developer.getByPlaceholder('Enter email address').fill(email);
  await developer.getByPlaceholder('Enter password').fill(password);
  await developer.getByRole('button', { name: 'Login with password' }).click();
  await expect(developer).toHaveURL(/\/home/);
  const initial = (await saved(owner)) ?? 'Arrival';
  await Promise.all([openApp(owner, url), developer.goto(url)]);
  for (const editor of [owner, developer])
    await expect(depot(editor)).toHaveValue(initial, { timeout: 25000 });
}

async function submit(page: Page) {
  const [resp] = await Promise.all([
    page.waitForResponse(
      (r) => r.request().method() === 'PUT' && r.url().endsWith(path),
    ),
    page.getByRole('button', { name: 'Save Config', exact: true }).click(),
  ]);
  return resp.status();
}

async function verifyLiveDepot(page: Page, expected: string) {
  const detail = '/api/v1/plugins/e2e/DeliveryDesk';
  await expect
    .poll(async () => (await api(page.request, 'GET', detail)).plugin.status, {
      timeout: 30_000,
    })
    .toBe('initialized');
  const { installation_uuid } = await api(
    page.request,
    'GET',
    detail + '/permissions',
  );
  const response = await page.request.post(
    apiUrl + '/plugins/webhooks/' + installation_uuid + '/parcel/verify',
    { data: { order: 'verify' } },
  );
  expect(response.status()).toBe(200);
  expect(await response.json()).toMatchObject({ depot: expected });
}

test('a stale developer draft cannot overwrite the owner and survives the conflict', async ({
  page,
  browser,
}) => {
  const other = await browser.newPage();
  try {
    await editTogether(page, other, 'later@langbot.test');
    await depot(page).fill('East desk');
    await depot(other).fill('West desk');
    expect(await submit(page)).toBe(200);
    expect(await saved(page)).toBe('East desk');
    const status = await submit(other);
    expect({ status, persisted: await saved(page) }).toEqual({
      status: 409,
      persisted: 'East desk',
    });
    await expect(depot(other)).toHaveValue('West desk');
    await expect(
      other.getByRole('alert').filter({ hasText: 'Settings changed' }),
    ).toBeVisible();
    await expect(
      other.getByRole('button', { name: 'Save Config', exact: true }),
    ).toBeDisabled();
    await other
      .getByRole('button', { name: 'Discard draft and reload' })
      .click();
    await expect(depot(other)).toHaveValue('East desk', { timeout: 25000 });
    await depot(other).fill('Reviewed desk');
    expect(await submit(other)).toBe(200);
    expect(await saved(page)).toBe('Reviewed desk');
    await depot(other).fill('Final desk');
    expect(await submit(other)).toBe(200);
    expect(await saved(page)).toBe('Final desk');
    await verifyLiveDepot(page, 'Final desk');
  } finally {
    await other.close();
  }
});

test('concurrent plugin saves have one winner and preserve its value after restart', async ({
  page,
  browser,
}) => {
  const other = await browser.newPage();
  try {
    await editTogether(page, other, 'parallel@langbot.test');
    const values = ['North desk', 'South desk'];
    await depot(page).fill(values[0]);
    await depot(other).fill(values[1]);
    const statuses = await Promise.all([submit(page), submit(other)]);
    const persisted = await saved(page);
    expect([...statuses].sort(), 'stored value ' + persisted).toEqual([
      200, 409,
    ]);
    expect(persisted).toBe(values[statuses.indexOf(200)]);
    const loser = statuses.indexOf(409);
    await expect(depot([page, other][loser])).toHaveValue(values[loser]);
    await expect(
      [page, other][loser]
        .getByRole('alert')
        .filter({ hasText: 'Settings changed' }),
    ).toBeVisible();
    await page.goto('about:blank');
    await other.goto('about:blank');
    // Verify the winning worker before testing durability across a clean restart.
    await verifyLiveDepot(page, persisted);
    await restartCore();
    await page.goto(url);
    await expect(depot(page)).toHaveValue(persisted, { timeout: 25000 });
    expect(await saved(page)).toBe(persisted);
    await verifyLiveDepot(page, persisted);
  } finally {
    await other.close();
  }
});
