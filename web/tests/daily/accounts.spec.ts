import { test, expect, type Page } from './observed';
import { openApp, restartCore, api } from './stack';

const settings = '/home?action=showAccountSettings';
const list = '/api/v1/user/passkeys';
const empty = 'No passkeys registered yet';
const waitFor = (page: Page, suffix: string) =>
  page.waitForResponse(
    (r) => new URL(r.url()).pathname === '/api/v1/user/' + suffix,
  );

test('owner settings show the same local second factor status as the workspace account list', async ({
  page,
}) => {
  const [status, accountList, keys] = await Promise.all([
    waitFor(page, 'totp/status'),
    waitFor(page, 'totp/accounts'),
    waitFor(page, 'passkeys'),
    openApp(page, settings),
  ]);
  expect((await status.json()).data.enabled).toBe(false);
  expect((await accountList.json()).data.accounts).toMatchObject([
    { user: 'admin@langbot.test', enabled: false },
  ]);
  expect((await keys.json()).data).toEqual([]);
  await expect(page.getByText(empty)).toBeVisible();
  await expect(page.getByRole('button', { name: 'Add Passkey' })).toBeEnabled();
});

test('use a new passkey after restart and remove only the renamed entry', async ({
  page,
  context,
  request,
}) => {
  // This device belongs only to this Chromium test. Core performs the real
  // WebAuthn registration and login for the disposable workspace owner.
  const cdp = await context.newCDPSession(page);
  await cdp.send('WebAuthn.enable');
  const { authenticatorId } = await cdp.send(
    'WebAuthn.addVirtualAuthenticator',
    {
      options: {
        protocol: 'ctap2',
        transport: 'internal',
        hasResidentKey: true,
        hasUserVerification: true,
        isUserVerified: true,
        automaticPresenceSimulation: true,
      },
    },
  );
  try {
    // Keep the virtual authenticator on this page without signing in again on navigation.
    const onboarding = await openApp(page, settings);
    await onboarding.dispose();
    await expect(page.getByText(empty)).toBeVisible();
    page.once('dialog', (d) => d.accept('Daily device'));
    const [registered] = await Promise.all([
      waitFor(page, 'passkey/register/verify'),
      page.getByRole('button', { name: 'Add Passkey' }).click(),
    ]);
    expect((await registered.json()).code).toBe(0);
    await expect(page.getByText('Daily device', { exact: true })).toBeVisible();
    const [item] = await api(request, 'GET', list);
    expect(item.name).toBe('Daily device');
    page.once('dialog', (d) => d.accept('Warehouse device'));
    const [renamed] = await Promise.all([
      waitFor(page, 'passkey/' + item.uuid),
      page.getByRole('button', { name: 'Rename', exact: true }).click(),
    ]);
    expect(renamed.request().method()).toBe('PATCH');
    await expect(
      page.getByText('Warehouse device', { exact: true }),
    ).toBeVisible();
    await page.keyboard.press('Escape');
    await page.getByRole('button', { name: /admin@langbot\.test/i }).click();
    await page.getByRole('menuitem', { name: 'Logout' }).click();
    await expect(page).toHaveURL('/login');
    await page.goto('about:blank');
    await restartCore();
    const [session] = await Promise.all([
      waitFor(page, 'check-token'),
      page.goto('/login'),
    ]);
    expect(session.status()).toBe(401);
    const [signedIn] = await Promise.all([
      waitFor(page, 'passkey/auth/verify'),
      page.getByRole('button', { name: 'Sign in with Passkey' }).click(),
    ]);
    expect((await signedIn.json()).code).toBe(0);
    await expect(
      page.getByRole('button', { name: /admin@langbot\.test/i }),
    ).toBeVisible();
    await page.goto(settings);
    await expect(
      page.getByText('Warehouse device', { exact: true }),
    ).toBeVisible();
    page.once('dialog', (d) => d.accept());
    const [removed] = await Promise.all([
      waitFor(page, 'passkey/' + item.uuid),
      page.getByRole('button', { name: 'Delete', exact: true }).click(),
    ]);
    expect(removed.request().method()).toBe('DELETE');
    await expect(page.getByText(empty)).toBeVisible();
    expect(await api(request, 'GET', list)).toEqual([]);
  } finally {
    await cdp.send('WebAuthn.removeVirtualAuthenticator', { authenticatorId });
    await cdp.detach();
  }
});
