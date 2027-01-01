import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect, test } from './observed';
import {
  account,
  consent,
  englishApp,
  signInWithPassword,
} from './space-login';
import { restartCore } from './stack';

const owner = 'owner@langbot.test';
const password = process.env.LANGBOT_FIRST_PASSWORD!;
// A new Playwright worker must still compare against the original owner.
const ownerPath = () =>
  join(process.env.LANGBOT_RESTART_DIR!, 'first-owner-id');

test.beforeEach(async ({ page }) => englishApp(page));

test('Initialize an empty instance through Space and set the first password before restarting', async ({
  page,
}) => {
  await consent(page, owner, 'init');
  await page.getByRole('button', { name: 'Skip', exact: true }).click();
  await page
    .getByRole('dialog', { name: 'Skip' })
    .getByRole('button', { name: 'OK', exact: true })
    .click();
  await expect(page.getByText('Execution Success Rate').first()).toBeVisible();
  await expect(page).toHaveURL('/home/monitoring');
  const info = await account(page, owner);
  expect(info).toMatchObject({ account_type: 'space', has_password: false });
  writeFileSync(ownerPath(), info.account_uuid, { flag: 'wx' });
  await page.getByRole('button', { name: 'Set Password', exact: true }).click();
  const dialog = page.getByRole('dialog', {
    name: 'Set Password',
    exact: true,
  });
  await dialog.getByLabel('New Password', { exact: true }).fill(password);
  await dialog
    .getByLabel('Confirm New Password', { exact: true })
    .fill(password);
  const [saved] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith('/api/v1/user/set-password')),
    dialog.getByRole('button', { name: 'Save', exact: true }).click(),
  ]);
  expect(saved.status()).toBe(200);
  await expect(
    page.getByRole('button', { name: 'Change Password', exact: true }),
  ).toBeVisible();
  expect(await account(page, owner)).toMatchObject({
    account_uuid: info.account_uuid,
    account_type: 'space',
    has_password: true,
  });
  await page.goto('about:blank');
  await restartCore();
});

test('Sign in with the first password after restarting and keep the original Space owner', async ({
  page,
}) => {
  await signInWithPassword(page, owner, password);
  expect(await account(page, owner)).toMatchObject({
    account_type: 'space',
    has_password: true,
    account_uuid: readFileSync(ownerPath(), 'utf8'),
  });
});

test('Sign in again through Space without creating a second owner or clearing the password', async ({
  page,
}) => {
  await consent(page, owner, 'login');
  expect(await account(page, owner)).toMatchObject({
    account_type: 'space',
    has_password: true,
    account_uuid: readFileSync(ownerPath(), 'utf8'),
  });
});
