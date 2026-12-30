import { test, expect, type Page } from './observed';
import { restartCore } from './stack';

const owner = process.env.LANGBOT_FIRST_USER!;
const initial = process.env.LANGBOT_FIRST_PASSWORD!;
const updated = initial + 'Alt';
const recovered = initial + 'Return';

async function prepare(page: Page) {
  await page.addInitScript(() => {
    localStorage.setItem('langbot_language', 'en-US');
  });
}

test.beforeEach(async ({ page }) => prepare(page));

async function login(page: Page, password: string) {
  await page.goto('/login');
  await page.getByPlaceholder('Enter email address').fill(owner);
  await page.getByPlaceholder('Enter password', { exact: true }).fill(password);
  await page.getByRole('button', { name: 'Login with password' }).click();
  await expect(page).toHaveURL(/\/(home\/bots|wizard)$/);
}

test('initialize the first owner from the registration form and sign in after restart', async ({
  page,
}) => {
  await page.goto('/register');
  await page.getByPlaceholder('Enter email address').fill(owner);
  await page.getByPlaceholder('Enter password', { exact: true }).fill(initial);
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' &&
        r.url().endsWith('/api/v1/user/init'),
    ),
    page
      .getByRole('button', { name: 'Register with email and password' })
      .click(),
  ]);
  expect((await response.json()).code).toBe(0);
  await expect(page).toHaveURL('/login');
  await page.goto('about:blank');
  await restartCore();
  await login(page, initial);
  await expect(page).toHaveURL('/wizard');
  await page.getByRole('button', { name: 'Skip', exact: true }).click();
  await page
    .getByRole('dialog', { name: 'Skip' })
    .getByRole('button', { name: 'OK', exact: true })
    .click();
  await expect(page).toHaveURL('/home/bots');
  await expect(page.getByTestId('start-bot')).toBeVisible();
  await expect(page.getByTestId('sidebar-guide')).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: /owner@langbot\.test/i }),
  ).toBeVisible();
});

test('save a password change on the owner profile and use it in a fresh browser', async ({
  page,
  browser,
}) => {
  await login(page, initial);
  await page.goto('/home?action=showAccountSettings');
  await page
    .getByRole('button', { name: 'Change Password', exact: true })
    .click();
  const dialog = page.getByRole('dialog', { name: 'Change Password' });
  await dialog.getByPlaceholder('Enter current password').fill(initial);
  await dialog.getByPlaceholder('Enter new password').fill(updated);
  await dialog.getByPlaceholder('Confirm new password').fill(updated);
  const [result] = await Promise.all([
    page.waitForResponse((r) =>
      r.url().endsWith('/api/v1/user/change-password'),
    ),
    dialog.getByRole('button', { name: 'Save', exact: true }).click(),
  ]);
  expect((await result.json()).code).toBe(0);
  await expect(dialog).toHaveCount(0);
  const other = await browser.newPage({ locale: 'en-US' });
  try {
    await prepare(other);
    await login(other, updated);
    await expect(
      other.getByRole('button', { name: /owner@langbot\.test/i }),
    ).toBeVisible();
  } finally {
    await other.close();
  }
});

test('recover the disposable owner through the configured recovery form and reopen the same workspace', async ({
  page,
}) => {
  await page.goto('/reset-password');
  await page.getByPlaceholder('Enter email address').fill(owner);
  await page
    .getByPlaceholder('Enter recovery key')
    .fill(process.env.LANGBOT_TEST_RECOVERY!);
  await page.getByPlaceholder('Enter new password').fill(recovered);
  const [result] = await Promise.all([
    page.waitForResponse((r) =>
      r.url().endsWith('/api/v1/user/reset-password'),
    ),
    page.getByRole('button', { name: 'Reset Password', exact: true }).click(),
  ]);
  expect((await result.json()).code).toBe(0);
  await expect(page).toHaveURL('/login');
  await login(page, recovered);
  await expect(
    page.getByRole('button', { name: /owner@langbot\.test/i }),
  ).toBeVisible();
});
