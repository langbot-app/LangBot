import {
  expect,
  test,
  type APIRequestContext,
  type Page,
} from '@playwright/test';
import { api, openApp, pipelineId, restartCore } from './stack';

const membersPage = '/home?action=showWorkspaceMembers';
const row = (page: Page, email: string) =>
  page.locator('[data-slot="item"]').filter({ hasText: email });
async function invite(page: Page, email: string) {
  await openApp(page, membersPage);
  await page.getByPlaceholder('member@example.com').fill(email);
  const role = page.getByRole('combobox', {
    name: 'Role of the invited member',
  });
  if ((await role.innerText()) !== 'Viewer') {
    await role.click();
    await page.getByRole('option', { name: 'Viewer', exact: true }).click();
  }
  const response = page.waitForResponse(
    (r) => r.request().method() === 'POST' && r.url().endsWith('/invitations'),
  );
  await page.getByRole('button', { name: 'Create invitation' }).click();
  const result = await (await response).json();
  expect(result.code).toBe(0);
  expect(result.data.delivery.status).toBe('link_only');
  expect(result.data.invitation.role).toBe('viewer');
  await expect(row(page, email)).toBeVisible();
  return result.data.token as string;
}

async function openInvite(guest: Page, inviteToken: string) {
  await guest.addInitScript(() => {
    localStorage.setItem('langbot_language', 'en-US');
    localStorage.setItem('langbot_sidebar_guide_v1', 'completed');
    localStorage.setItem('langbot_pipeline_setup_guide_v1', 'completed');
  });
  await guest.goto('/invitations/accept#token=' + inviteToken);
}

async function readRoles(request: APIRequestContext, email: string) {
  const { workspace } = await api(request, 'GET', '/api/v1/workspaces/current');
  const { members } = await api(
    request,
    'GET',
    `/api/v1/workspaces/${workspace.uuid}/members`,
  );
  return members
    .filter((m: { email: string }) => m.email === email)
    .map((m: { role: string }) => m.role);
}

test('a revoked invitation stays closed after restart and an unrelated invitation remains open', async ({
  page,
  browser,
  request,
}) => {
  const email = 'withdrawn@langbot.test';
  const other = 'pending@langbot.test';
  const invitation = await invite(page, email);
  const pending = await invite(page, other);
  await row(page, email)
    .getByRole('button', { name: 'Revoke invitation' })
    .click();
  await expect(
    page.getByText('Invitation revoked', { exact: true }),
  ).toBeVisible();
  await expect(row(page, email)).toHaveCount(0);
  await restartCore();
  await page.goto(membersPage);
  await expect(row(page, other)).toBeVisible();
  await expect(row(page, email)).toHaveCount(0);
  const guest = await browser.newPage();
  try {
    await openInvite(guest, invitation);
    await expect(guest.getByTestId('invitation-error')).toContainText(
      'This invitation was revoked.',
    );
    await expect(guest.locator('#invite-email')).toHaveCount(0);
    await openInvite(guest, pending);
    await expect(guest.locator('#invite-email')).toBeVisible();
    expect(await readRoles(request, email)).toEqual([]);
  } finally {
    await guest.close();
  }
});

test('register a viewer from a one-time invitation and refresh both member lists', async ({
  page,
  request,
  browser,
}) => {
  const email = 'shipping@langbot.test';
  const link = await invite(page, email);
  const guest = await browser.newPage();
  try {
    await openInvite(guest, link);
    await guest.locator('#invite-email').fill(email);
    await guest.locator('#invite-password').fill('member-password');
    await guest.locator('#invite-password-confirm').fill('member-password');
    await guest
      .getByRole('button', { name: 'Create account and accept' })
      .click();
    await expect(guest).toHaveURL(/\/login\?invitation=1$/);
    await page.goto(membersPage);
    await expect(row(page, email).getByRole('combobox')).toHaveText('Viewer');
    expect(await readRoles(request, email)).toEqual(['viewer']);
    await openInvite(guest, link);
    await expect(guest.getByTestId('invitation-error')).toContainText(
      'This invitation was already used.',
    );
    expect(await readRoles(request, email)).toEqual(['viewer']);
  } finally {
    await guest.close();
  }
});

test('an owner changes a logged-in viewer to developer then restores read-only access', async ({
  browser,
  page,
  request,
}) => {
  const email = 'roles@langbot.test';
  const link = await invite(page, email);
  const guest = await browser.newPage();
  try {
    await openInvite(guest, link);
    await guest.locator('#invite-email').fill(email);
    await guest.locator('#invite-password').fill('member-password');
    await guest.locator('#invite-password-confirm').fill('member-password');
    await guest
      .getByRole('button', { name: 'Create account and accept' })
      .click();
    await expect(guest).toHaveURL(/\/login\?invitation=1$/);
    await guest.getByPlaceholder('Enter email address').fill(email);
    await guest.getByPlaceholder('Enter password').fill('member-password');
    await guest.getByRole('button', { name: 'Login with password' }).click();
    await expect(guest).toHaveURL(/\/home/);
    const path = `/home/pipelines?id=${pipelineId}`;
    await guest.goto(path);
    const edit = guest.getByRole('button', { name: 'Edit basic information' });
    const configuration = guest
      .getByRole('region', { name: 'Configuration', exact: true })
      .getByRole('textbox');
    const title = guest.getByRole('heading', { name: /Runner boundary QA/ });
    await expect(title).toBeVisible();
    await expect(configuration).toHaveValue('e2e echo');
    await expect(edit).toHaveCount(0);
    await page.goto(membersPage);
    for (const role of ['Developer', 'Viewer']) {
      await row(page, email).getByRole('combobox').click();
      const response = page.waitForResponse(
        (r) =>
          r.request().method() === 'PATCH' && r.url().includes('/members/'),
      );
      await page.getByRole('option', { name: role, exact: true }).click();
      expect((await (await response).json()).code).toBe(0);
      expect(await readRoles(request, email)).toEqual([role.toLowerCase()]);
      await guest.reload();
      await expect(title).toBeVisible();
      // Check the loaded editor, not just the initial read-only shell.
      await expect(configuration).toHaveValue('e2e echo');
      if (role === 'Developer') {
        await edit.click();
        const dialog = guest.getByRole('dialog');
        await dialog.getByLabel('Description').fill('Updated by developer');
        const saved = guest.waitForResponse(
          (r) =>
            r.request().method() === 'PUT' &&
            r.url().endsWith(`/api/v1/pipelines/${pipelineId}`),
        );
        await dialog.getByRole('button', { name: 'Save', exact: true }).click();
        expect((await (await saved).json()).code).toBe(0);
      } else {
        await expect(edit).toHaveCount(0);
        await expect(configuration).not.toBeEditable();
      }
      // Check the member's edit from the owner's separate API client.
      const result = await api(
        request,
        'GET',
        `/api/v1/pipelines/${pipelineId}`,
      );
      expect(result.pipeline.description).toBe('Updated by developer');
    }
  } finally {
    await guest.close();
  }
});
