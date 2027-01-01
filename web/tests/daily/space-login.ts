import { expect, type Page } from './observed';

export async function englishApp(page: Page) {
  await page.addInitScript(() => {
    localStorage.setItem('langbot_language', 'en-US');
    localStorage.setItem('langbot_sidebar_guide_v1', 'completed');
    localStorage.setItem('langbot_pipeline_setup_guide_v1', 'completed');
  });
}

export async function signInWithPassword(
  page: Page,
  user: string,
  password: string,
) {
  await page.goto('/login');
  await page.getByPlaceholder('Enter email address').fill(user);
  await page.getByPlaceholder('Enter password').fill(password);
  await page
    .getByRole('button', { name: 'Login with password', exact: true })
    .click();
  await expect(page).toHaveURL('/home/monitoring');
}

export async function account(page: Page, email: string) {
  // Ignore any dashboard reads still in flight when changing pages.
  await page.goto('about:blank');
  const [{ data }] = await Promise.all([
    page
      .waitForResponse((r) => new URL(r.url()).pathname === '/api/v1/user/info')
      .then((r) => r.json()),
    page.goto('/home/bots?action=showAccountSettings'),
  ]);
  await expect(page.getByTestId('account-identity')).toContainText(email);
  expect(data.user).toBe(email);
  expect(data.account_uuid).toBeTruthy();
  return data as {
    account_uuid: string;
    account_type: string;
    has_password: boolean;
  };
}

export async function consent(
  page: Page,
  email: string,
  mode: 'bind' | 'login' | 'init',
) {
  if (mode !== 'bind')
    await page.goto(mode === 'init' ? '/register' : '/login');
  const start = mode === 'bind' ? 'bind-authorize-url' : 'authorize-url';
  const button = {
    bind: 'Bind',
    login: 'Login with LangBot Account',
    init: 'Initialize with LangBot Account',
  }[mode];
  const [authorize] = await Promise.all([
    page.waitForResponse(
      (r) => new URL(r.url()).pathname === '/api/v1/user/space/' + start,
    ),
    page.getByRole('button', { name: button, exact: true }).click(),
  ]);
  expect(authorize.status()).toBe(200);
  const approve = page.getByRole('button', { name: 'Approve local sign-in' });
  await expect(approve).toBeVisible();
  expect(new URL(page.url()).hostname).toBe('127.0.0.1');
  await expect(page.getByText(email, { exact: true })).toBeVisible();
  const path =
    mode === 'bind' ? '/api/v1/user/bind-space' : '/api/v1/user/space/callback';
  const callback = page.waitForResponse(
    (r) =>
      new URL(r.url()).pathname === path && r.request().method() === 'POST',
  );
  await approve.click();
  if (mode === 'bind') {
    await expect(
      page.getByText('Confirm Binding', { exact: true }),
    ).toBeVisible();
    await page.getByRole('button', { name: 'Confirm', exact: true }).click();
  }
  // Navigation may release Chromium's response body. The destination and
  // authenticated account checks establish that Core accepted the callback.
  expect((await callback).status()).toBe(200);
  await expect(page).toHaveURL(
    mode === 'init' ? '/wizard' : '/home/monitoring',
    { timeout: 15000 },
  );
}
