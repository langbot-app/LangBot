import jsQR from 'jsqr';
import { TOTP, URI } from 'otpauth';
import { test, expect, type Page } from './observed';
import { api, openApp, restartCore } from './stack';

const owner = 'admin@langbot.test';
const member = 'operator@langbot.test';
const settings = '/home?action=showAccountSettings';
const field = (page: Page, email: string) =>
  page
    .locator('[data-slot="item"]')
    .filter({ hasText: email })
    .filter({
      has: page.getByRole('button', { name: /^(Enable|Manage|Re-bind)$/ }),
    });
const saved = 'I have saved these codes';
const confirm = 'Verify and Enable';
const ownStatus = (page: Page) =>
  api(page.request, 'GET', '/api/v1/user/totp/status');

// Emulate scanning only the enrollment image in our disposable test UI.
// The provisioning data and codes stay in memory for this test.
async function enroll(page: Page, email: string, managed = false) {
  const row = field(page, email);
  await row.getByRole('button', { name: 'Enable', exact: true }).click();
  const image = page.getByAltText('Two-factor authentication QR code');
  await expect(image).toBeVisible();
  const pixels = await image.evaluate(async (element: HTMLImageElement) => {
    await element.decode();
    const canvas = document.createElement('canvas');
    const size = element.naturalWidth;
    canvas.width = size;
    canvas.height = size;
    const context = canvas.getContext('2d')!;
    context.drawImage(element, 0, 0);
    return {
      size,
      rgba: Array.from(context.getImageData(0, 0, size, size).data),
    };
  });
  const qr = jsQR(new Uint8ClampedArray(pixels.rgba), pixels.size, pixels.size);
  if (!qr)
    throw new Error(
      'The test authenticator could not scan the enrollment image',
    );
  const device = URI.parse(qr.data);
  if (!(device instanceof TOTP) || !device.label.includes(email))
    throw new Error('Unexpected authenticator type or account');
  await page
    .locator(managed ? '#totp-admin-code' : '#totp-code')
    .fill(device.generate());
  await page.getByRole('button', { name: confirm, exact: true }).click();
  return recovery(page);
}

async function recovery(page: Page) {
  const card = page.getByRole('dialog', {
    name: 'Recovery codes',
    exact: true,
  });
  await expect(card).toBeVisible({ timeout: 15000 });
  const codes = await card.locator('code').allTextContents();
  expect(new Set(codes).size).toBe(4);
  await card.getByRole('button', { name: saved, exact: true }).click();
  await expect(card).toHaveCount(0);
  return codes;
}

async function manage(page: Page, action: string, code: string) {
  await field(page, owner)
    .getByRole('button', { name: 'Manage', exact: true })
    .click();
  const submit = page.getByRole('button', { name: action, exact: true });
  await submit.click();
  await page.locator('#totp-manage-code').fill(code);
  await submit.click();
}

test('close enrollment before confirming without enabling a factor or issuing recovery codes', async ({
  page,
}) => {
  await openApp(page, settings);
  const row = field(page, owner);
  await row.getByRole('button', { name: 'Enable', exact: true }).click();
  await expect(
    page.getByAltText('Two-factor authentication QR code'),
  ).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(
    row.getByRole('button', { name: 'Enable', exact: true }),
  ).toBeVisible();
  expect((await ownStatus(page)).enabled).toBe(false);
});

test('enroll the disposable owner, replace the recovery set and confirm a normal second-factor login after restart', async ({
  page,
  browser,
}) => {
  await openApp(page, settings);
  const first = await enroll(page, owner);
  await expect
    .poll(() => ownStatus(page))
    .toMatchObject({ enabled: true, recovery_codes_remaining: 4 });
  await manage(page, 'Regenerate recovery codes', first[0]);
  const replacement = await recovery(page);
  expect(replacement.some((value) => first.includes(value))).toBe(false);
  await page.goto('about:blank');
  await restartCore();
  const fresh = await browser.newPage({ locale: 'en-US' });
  try {
    await fresh.goto('/login');
    await fresh.getByPlaceholder('Enter email address').fill(owner);
    await fresh
      .getByPlaceholder('Enter password', { exact: true })
      .fill('admin');
    await fresh.getByRole('button', { name: 'Login with password' }).click();
    await fresh.getByText('Use a recovery code', { exact: true }).click();
    await fresh.getByPlaceholder('Enter recovery code').fill(replacement[0]);
    const [verification] = await Promise.all([
      fresh.waitForResponse((r) =>
        r.url().endsWith('/api/v1/user/totp/verify'),
      ),
      fresh.getByRole('button', { name: 'Verify', exact: true }).click(),
    ]);
    expect((await verification.json()).code).toBe(0);
    await expect(fresh).toHaveURL(/\/home(?:\/|$)/);
    await expect
      .poll(() => ownStatus(page))
      .toMatchObject({ enabled: true, recovery_codes_remaining: 3 });
  } finally {
    await fresh.close();
  }
  await page.goto(settings);
  await manage(page, 'Disable Two-Factor Authentication', replacement[1]);
  await expect(
    field(page, owner).getByRole('button', { name: 'Enable', exact: true }),
  ).toBeVisible();
  expect((await ownStatus(page)).enabled).toBe(false);
});

test('an owner completes guided enrollment for an invited test member without changing the owner profile', async ({
  page,
  request,
  browser,
}) => {
  const { workspace } = await api(request, 'GET', '/api/v1/workspaces/current');
  const invitation = await api(
    request,
    'POST',
    '/api/v1/workspaces/' + workspace.uuid + '/invitations',
    { email: member, role: 'viewer' },
  );
  const guest = await browser.newPage({ locale: 'en-US' });
  try {
    await guest.goto('/invitations/accept#token=' + invitation.token);
    const password = crypto.randomUUID();
    await guest.locator('#invite-email').fill(member);
    await guest.locator('#invite-password').fill(password);
    await guest.locator('#invite-password-confirm').fill(password);
    await guest
      .getByRole('button', { name: 'Create account and accept' })
      .click();
    await expect(guest).toHaveURL(/\/login\?invitation=1$/);
  } finally {
    await guest.close();
  }
  await openApp(page, settings);
  const before = await ownStatus(page);
  await enroll(page, member, true);
  await page.reload();
  await expect(
    field(page, member).getByRole('button', { name: 'Re-bind', exact: true }),
  ).toBeVisible();
  const { accounts } = await api(request, 'GET', '/api/v1/user/totp/accounts');
  expect(
    accounts.find((item: { user: string }) => item.user === member),
  ).toMatchObject({ enabled: true, recovery_codes_remaining: 4 });
  expect(await ownStatus(page)).toEqual(before);
});
