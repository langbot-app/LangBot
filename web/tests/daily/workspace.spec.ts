import { createServer } from 'node:http';
import {
  expect,
  test,
  type APIRequestContext,
  type Page,
  recordExpectedLogs,
} from './observed';
import { api, openApp, pipelineId, restartCore } from './stack';

const membersPage = '/home?action=showWorkspaceMembers';
const settingsPage = '/home?action=showWorkspaceSettings';
const row = (page: Page, email: string) =>
  page.locator('[data-slot="item"]').filter({ hasText: email });

async function invite(page: Page, email: string, selected = 'Viewer') {
  await openApp(page, membersPage);
  await page.getByPlaceholder('member@example.com').fill(email);
  const role = page.getByRole('combobox', {
    name: 'Role of the invited member',
  });
  if ((await role.innerText()) !== selected) {
    await role.click();
    await page.getByRole('option', { name: selected, exact: true }).click();
  }
  const response = page.waitForResponse(
    (r) => r.request().method() === 'POST' && r.url().endsWith('/invitations'),
  );
  await page.getByRole('button', { name: 'Create invitation' }).click();
  const result = await (await response).json();
  expect(result.code).toBe(0);
  expect(result.data.delivery.status).toBe('link_only');
  expect(result.data.invitation.role).toBe(selected.toLowerCase());
  await expect(row(page, email)).toContainText(selected);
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

async function submitRegistration(guest: Page, email: string) {
  await guest.locator('#invite-email').fill(email);
  await guest.locator('#invite-password').fill('member-password');
  await guest.locator('#invite-password-confirm').fill('member-password');
  await guest
    .getByRole('button', { name: 'Create account and accept' })
    .click();
}

async function register(guest: Page, link: string, email: string) {
  await openInvite(guest, link);
  await submitRegistration(guest, email);
  await expect(guest).toHaveURL(/\/login\?invitation=1$/);
}

async function signIn(guest: Page, email: string) {
  await guest.getByPlaceholder('Enter email address').fill(email);
  await guest.getByPlaceholder('Enter password').fill('member-password');
  await guest.getByRole('button', { name: 'Login with password' }).click();
  await expect(guest).toHaveURL(/\/home/);
}

async function readMembers(request: APIRequestContext) {
  const { workspace } = await api(request, 'GET', '/api/v1/workspaces/current');
  const path = `/api/v1/workspaces/${workspace.uuid}/members`;
  const { members } = await api(request, 'GET', path);
  return {
    path,
    members: members as { account_uuid: string; email: string; role: string }[],
  };
}

async function readRoles(request: APIRequestContext, email: string) {
  const { members } = await readMembers(request);
  return members.filter((m) => m.email === email).map((m) => m.role);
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
    await register(guest, link, email);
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
    await register(guest, link, email);
    await signIn(guest, email);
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

test('replace a pending invitation and grant only the newly selected role', async ({
  page,
  browser,
  request,
}) => {
  const email = 'dispatch@langbot.test';
  const old = await invite(page, email);
  const replacement = await invite(page, email, 'Operator');
  await page.goto(membersPage);
  await expect(row(page, email)).toContainText('Operator');
  const guest = await browser.newPage();
  try {
    await openInvite(guest, old);
    await expect(guest.getByTestId('invitation-error')).toContainText(
      'This invitation was revoked.',
    );
    expect(await readRoles(request, email)).toEqual([]);
    await register(guest, replacement, email);
    expect(await readRoles(request, email)).toEqual(['operator']);
    await page.goto(membersPage);
    await expect(row(page, email).getByRole('combobox')).toHaveText('Operator');
    await expect(
      row(page, email).getByRole('button', { name: 'Revoke invitation' }),
    ).toHaveCount(0);
  } finally {
    await guest.close();
  }
});

test('correct an invitation email mismatch without creating a stray member', async ({
  page,
  browser,
  request,
}) => {
  const email = 'packing@langbot.test';
  const typo = 'packign@langbot.test';
  const guest = await browser.newPage();
  try {
    await openInvite(guest, await invite(page, email));
    await expect(guest.getByTestId('invitation-email-hint')).toContainText(
      'p***@langbot.test',
    );
    const rejected = guest.waitForResponse((r) =>
      r.url().endsWith('/api/v1/invitations/accept'),
    );
    await submitRegistration(guest, typo);
    const response = await rejected;
    expect(response.status()).toBe(400);
    expect((await response.json()).code).toBe('invitation_email_mismatch');
    await expect(guest.getByTestId('invitation-error')).toContainText(
      'This invitation belongs to a different email address.',
    );
    expect(await readRoles(request, email)).toEqual([]);
    await guest.locator('#invite-email').fill(email);
    await guest
      .getByRole('button', { name: 'Create account and accept' })
      .click();
    await expect(guest).toHaveURL(/\/login\?invitation=1$/);
    expect(await readRoles(request, email)).toEqual(['viewer']);
    expect(await readRoles(request, typo)).toEqual([]);
  } finally {
    await guest.close();
  }
});

test('cancel a removal then remove only the selected workspace member', async ({
  page,
  browser,
  request,
}) => {
  const target = 'temporary@langbot.test';
  const neighbor = 'permanent@langbot.test';
  const guest = await browser.newPage();
  try {
    for (const email of [target, neighbor]) {
      await register(guest, await invite(page, email), email);
    }
  } finally {
    await guest.close();
  }
  await page.goto(membersPage);
  const { path, members } = await readMembers(request);
  const account = members.find((m) => m.email === target)?.account_uuid;
  expect(account).toBeTruthy();
  const remove = row(page, target).getByRole('button', {
    name: 'Remove member',
  });
  const dialog = page.getByRole('alertdialog', { name: 'Remove member' });
  await remove.click();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toBeHidden();
  expect(await readRoles(request, target)).toEqual(['viewer']);
  await remove.click();
  const deleted = page.waitForResponse(
    (r) =>
      r.request().method() === 'DELETE' &&
      r.url().endsWith(path + '/' + account),
  );
  await dialog.getByRole('button', { name: 'Confirm', exact: true }).click();
  expect(await (await deleted).json()).toMatchObject({
    code: 0,
    data: { account_uuid: account },
  });
  await expect(row(page, target)).toHaveCount(0);
  await page.goto(membersPage);
  await expect(row(page, neighbor).getByRole('combobox')).toHaveText('Viewer');
  await expect(row(page, target)).toHaveCount(0);
  expect((await readMembers(request)).members).toEqual(
    members.filter((m) => m.account_uuid !== account),
  );
});

test('a new schedule inherits the saved workspace time zone', async ({
  page,
  request,
}) => {
  await openApp(page, settingsPage);
  // A fresh draft also has a browser-local fallback. Pick a different zone.
  const local = await page.evaluate(
    () => Intl.DateTimeFormat().resolvedOptions().timeZone,
  );
  const zone = local === 'Europe/Berlin' ? 'Asia/Tokyo' : 'Europe/Berlin';
  const picker = page.getByTestId('workspace-timezone').getByRole('combobox');
  await picker.click();
  await page.getByPlaceholder('Search time zones').fill(zone);
  await page.getByRole('option', { name: zone, exact: true }).click();
  await expect(
    page.getByText('Time zone saved', { exact: true }),
  ).toBeVisible();
  expect(
    await api(request, 'GET', '/api/v1/workspaces/current/timezone'),
  ).toMatchObject({ timezone: zone, configured: true });
  await page.goto('/home/schedules');
  await page.getByLabel('New schedule', { exact: true }).click();
  const flow = page.locator('[data-create-flow]');
  await flow.getByLabel('Name').fill('Time zone check');
  await flow.getByRole('button', { name: 'Next' }).click();
  await expect(flow.getByRole('combobox', { name: 'Time zone' })).toHaveText(
    zone,
  );
});

test('a viewer sees the saved workspace language but cannot change it', async ({
  page,
  browser,
  request,
}) => {
  const email = 'reader@langbot.test';
  const guest = await browser.newPage();
  try {
    await register(guest, await invite(page, email), email);
    await signIn(guest, email);
    await page.goto(settingsPage);
    const language = (tab: Page) =>
      tab.getByRole('combobox', { name: 'Workspace language', exact: true });
    await language(page).click();
    await page.getByRole('option', { name: '日本語', exact: true }).click();
    await expect(
      page.getByText('Language saved', { exact: true }),
    ).toBeVisible();
    expect(
      (await api(request, 'GET', '/api/v1/workspaces/current/language'))
        .language,
    ).toBe('ja_JP');
    await guest.goto(settingsPage);
    await expect(language(guest)).toHaveText('日本語');
    await expect(language(guest)).toBeDisabled();
    await expect(guest.getByTestId('workspace-identity')).toContainText(
      'Viewer',
    );
    await expect(language(page)).toBeEnabled();
  } finally {
    await guest.close();
  }
});

const assistantSettings = '/home?action=showAssistantSettings';
const recordPath = '/api/v1/assistant/records/settings';
const retention = (page: Page) =>
  page.getByRole('combobox', { name: 'Assistant conversation records' });

test('cancel a shorter assistant retention then confirm and extend it after reload', async ({
  page,
  request,
}) => {
  await api(request, 'PUT', recordPath, { retention_days: 180 });
  await openApp(page, assistantSettings);
  const days = retention(page);
  await expect(days).toHaveText('180 days');
  const confirm = page.getByRole('alertdialog', {
    name: 'Delete older conversations?',
  });
  for (const action of ['Cancel', 'Confirm']) {
    await days.click();
    await page.getByRole('option', { name: '30 days', exact: true }).click();
    await expect(confirm).toContainText('older than 30 days');
    await confirm.getByRole('button', { name: action, exact: true }).click();
    const expected = action === 'Confirm' ? 30 : 180;
    await expect(days).toHaveText(expected + ' days');
    expect((await api(request, 'GET', recordPath)).retention_days).toBe(
      expected,
    );
  }
  await page.reload();
  await expect(days).toHaveText('30 days');
  await days.click();
  await page.getByRole('option', { name: 'Until deleted' }).click();
  await expect(days).toHaveText('Until deleted');
  await expect(confirm).toHaveCount(0);
  expect((await api(request, 'GET', recordPath)).retention_days).toBe(0);
});

test('export an empty assistant history without downloading a placeholder file', async ({
  page,
}) => {
  await openApp(page, assistantSettings);
  await page.getByRole('combobox', { name: 'Export range' }).click();
  await page.getByRole('option', { name: 'All records' }).click();
  const downloads: string[] = [];
  page.on('download', (d) => downloads.push(d.suggestedFilename()));
  const response = page.waitForResponse((r) =>
    r.url().endsWith('/api/v1/assistant/records/export'),
  );
  await page.getByRole('button', { name: 'Export JSONL' }).click();
  const file = await response;
  expect(file.status()).toBe(200);
  expect(await file.body()).toHaveLength(0);
  await expect(page.getByText('No records in this range')).toBeVisible();
  expect(downloads).toEqual([]);
});

test('a viewer can read retention but cannot export or open alert settings', async ({
  page,
  browser,
}) => {
  const email = 'records-viewer@langbot.test';
  const guest = await browser.newPage();
  try {
    await register(guest, await invite(page, email), email);
    await signIn(guest, email);
    const requests: string[] = [];
    guest.on('request', (r) => {
      const path = new URL(r.url()).pathname;
      if (
        path === '/api/v1/alerts/settings' ||
        path === '/api/v1/assistant/records/export'
      )
        requests.push(path);
    });
    await guest.goto(assistantSettings);
    await expect(retention(guest)).toBeVisible();
    await expect(retention(guest)).toBeDisabled();
    await expect(
      guest.getByRole('button', { name: 'Export JSONL' }),
    ).toHaveCount(0);
    await guest.goto('/home?action=showAlerts');
    await expect(guest.getByRole('tab', { name: 'General' })).toBeVisible();
    await expect(guest.locator('#alerts-enabled')).toHaveCount(0);
    expect(requests).toEqual([]);
  } finally {
    await guest.close();
  }
});

test('discard unsaved recovery notifications before saving the new preference', async ({
  page,
  request,
}) => {
  const path = '/api/v1/alerts/settings';
  const initial = (await api(request, 'GET', path)).settings;
  await openApp(page, '/home?action=showAlerts');
  const toggle = page.locator('#alerts-resolved');
  const save = page.getByRole('button', { name: 'Save', exact: true });
  await expect(toggle).toBeChecked({ checked: initial.notify_resolved });
  await toggle.click();
  await expect(save).toBeEnabled();
  await expect(page.getByRole('button', { name: 'Send test' })).toBeDisabled();
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(toggle).toBeChecked({ checked: initial.notify_resolved });
  await expect(save).toBeDisabled();
  expect((await api(request, 'GET', path)).settings).toEqual(initial);
  await toggle.click();
  await save.click();
  await expect(page.getByText('Alert settings saved')).toBeVisible();
  await page.reload();
  await expect(toggle).toBeChecked({ checked: !initial.notify_resolved });
  expect((await api(request, 'GET', path)).settings).toEqual({
    ...initial,
    notify_resolved: !initial.notify_resolved,
  });
});

test('an alert test with all destinations off leaves the delivery log empty', async ({
  page,
  request,
}) => {
  const path = '/api/v1/alerts';
  const initial = (await api(request, 'GET', path + '/settings')).settings;
  await api(request, 'PUT', path + '/settings', {
    ...initial,
    email_channel: 'off',
    webhook_ids: [],
    extra_recipients: [],
  });
  await openApp(page, '/home?action=showAlerts');
  await expect(
    page.getByRole('radio', { name: 'Off', exact: true }),
  ).toBeChecked();
  // Only exercise the no-destination path on the isolated Core.
  expect(
    (await api(request, 'GET', path + '/settings')).settings,
  ).toMatchObject({
    email_channel: 'off',
    webhook_ids: [],
    extra_recipients: [],
  });
  await page.getByRole('button', { name: 'Send test' }).click();
  await expect(page.getByText(/No channel is set up yet/)).toBeVisible();
  expect((await api(request, 'GET', path + '/deliveries')).deliveries).toEqual(
    [],
  );
});

test('reset a collection draft and persist only the revised operation log window', async ({
  page,
  request,
}) => {
  const path = '/api/v1/settings/governance';
  const original = await api(request, 'GET', path);
  const seconds = original.dedupe_window_seconds === 47 ? 48 : 47;
  await openApp(page, '/home?action=showOperationTrace');
  const open = page.getByRole('button', { name: 'Collection settings' });
  await open.click();
  const dialog = page.getByRole('dialog', { name: 'Collection settings' });
  const input = dialog.getByLabel('Dedupe window (s)');
  await expect(input).toHaveValue(String(original.dedupe_window_seconds));
  await input.fill(String(seconds));
  await dialog.getByRole('button', { name: 'Reset', exact: true }).click();
  await expect(input).toHaveValue(String(original.dedupe_window_seconds));
  await expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled();
  await input.fill(String(seconds));
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(page.getByText('Settings saved', { exact: true })).toBeVisible();
  await page.reload();
  await open.click();
  await expect(input).toHaveValue(String(seconds));
  expect(await api(request, 'GET', path)).toMatchObject({
    configured_level: original.configured_level,
    retention_days: original.retention_days,
    max_rows: original.max_rows,
    dedupe_window_seconds: seconds,
  });
});

const servicesPage = '/home?action=showServiceSettings';
const servicesPath = '/api/v1/workspaces/current/services';

async function chooseService(
  page: Page,
  kind: 'render' | 'search',
  label: string,
) {
  const panel = page.getByTestId('workspace-services-' + kind);
  await panel.getByRole('combobox').click();
  await page.getByRole('option', { name: label, exact: true }).click();
  return panel;
}

test('save rendering independently of an incomplete search provider draft', async ({
  page,
  request,
}) => {
  const searchPath = servicesPath + '/search';
  const renderPath = servicesPath + '/render';
  const original = await api(request, 'GET', searchPath);
  expect(original.services.search.provider).toBe('space');
  await openApp(page, servicesPage);
  const search = await chooseService(page, 'search', 'DeepSeek');
  await expect(search.getByRole('button', { name: 'Save' })).toBeDisabled();
  await expect(search.getByRole('button', { name: 'Test' })).toBeDisabled();
  const render = await chooseService(page, 'render', 'Off');
  const save = render.getByRole('button', { name: 'Save' });
  const probe = render.getByRole('button', { name: 'Test' });
  await save.click();
  await expect(probe).toBeEnabled();
  await expect(search.getByRole('combobox')).toHaveText('DeepSeek');
  expect((await api(request, 'GET', renderPath)).services.render.provider).toBe(
    'off',
  );
  expect(await api(request, 'GET', searchPath)).toEqual(original);
  await page.reload();
  await expect(search.getByRole('combobox')).toHaveText('LangBot Space');
  await expect(render.getByRole('combobox')).toHaveText('Off');
  await chooseService(page, 'render', 'Automatic');
  await save.click();
  await expect(probe).toBeEnabled();
  expect(
    (await api(request, 'GET', renderPath)).services.render.provider,
  ).toBeNull();
});

test('probe only the saved self-hosted renderer after normalizing its URL', async ({
  page,
  request,
}) => {
  const calls: string[] = [];
  const server = createServer((req, res) => {
    calls.push(`${req.method} ${req.url}`);
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ status: 'ok' }));
  });
  const path = servicesPath + '/render';
  const initial = await api(request, 'GET', path);
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  try {
    const address = server.address();
    if (!address || typeof address === 'string')
      throw new Error('Missing renderer address');
    const base = `http://127.0.0.1:${address.port}`;
    await openApp(page, servicesPage);
    const render = await chooseService(page, 'render', 'Self-hosted');
    const url = render.getByRole('textbox', { name: 'Service URL' });
    const save = render.getByRole('button', { name: 'Save' });
    const probe = render.getByRole('button', { name: 'Test' });
    await url.fill('missing-protocol');
    await expect(save).toBeDisabled();
    await url.fill(' ' + base + '/// ');
    await expect(probe).toBeDisabled();
    await save.click();
    await expect(url).toHaveValue(base);
    await page.reload();
    await expect(url).toHaveValue(base);
    expect((await api(request, 'GET', path)).services.render).toMatchObject({
      provider: 'custom',
      url: base,
    });
    expect(calls).toEqual([]);
    await probe.click();
    await expect(
      page.getByText('Render service is working', { exact: true }),
    ).toBeVisible();
    expect(calls).toEqual(['GET /healthz']);
    await url.fill(base + '/draft');
    await expect(probe).toBeDisabled();
    await page.reload();
    await expect(url).toHaveValue(base);
    expect(calls).toEqual(['GET /healthz']);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    await api(request, 'PUT', path, {
      services: {
        render: {
          provider: initial.services.render.provider,
          url: initial.services.render.url,
        },
      },
    });
  }
});

test('refresh a disabled execution environment without provisioning or changing it', async ({
  page,
  request,
}) => {
  const path = '/api/v1/workspaces/current/sandbox';
  const original = await api(request, 'GET', path);
  expect(original).toMatchObject({ enabled: false, backends: [] });
  const writes: string[] = [];
  page.on('request', (r) => {
    if (new URL(r.url()).pathname.startsWith(path) && r.method() !== 'GET')
      writes.push(r.method());
  });
  await openApp(page, '/home?action=showExecutionEnvironmentSettings');
  const panel = page.getByRole('dialog');
  await expect(panel.getByText('Box is disabled')).toBeVisible();
  const [refresh] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(path + '?refresh=true')),
    panel.getByRole('button', { name: 'Check again' }).click(),
  ]);
  expect(await refresh.json()).toMatchObject({ code: 0, data: original });
  await expect(panel.getByText('Box is disabled')).toBeVisible();
  await expect(
    panel.getByRole('button', { name: 'Save changes' }),
  ).toBeDisabled();
  await expect(
    panel.getByRole('button', { name: 'Test connection' }),
  ).toHaveCount(0);
  expect(await api(request, 'GET', path)).toEqual(original);
  expect(writes).toEqual([]);
});

test('save a search provider, discard its pending replacement and switch back without testing it', async ({
  page,
  request,
}) => {
  const path = servicesPath + '/search';
  const initial = await api(request, 'GET', path);
  expect(initial.services.search).toEqual({ provider: 'space', api_key: '' });
  const probes: string[] = [];
  page.on('request', (r) => {
    if (r.url().endsWith(path + '/test')) probes.push(r.method());
  });
  try {
    await openApp(page, servicesPage);
    const search = await chooseService(page, 'search', 'DeepSeek');
    const input = search.getByLabel('API key', { exact: true });
    const save = search.getByRole('button', { name: 'Save' });
    async function saveProvider(provider: 'deepseek' | 'space') {
      // Save is also disabled while the write is still in flight.
      const [response] = await Promise.all([
        page.waitForResponse(
          (r) =>
            r.request().method() === 'PUT' &&
            new URL(r.url()).pathname === path,
        ),
        save.click(),
      ]);
      expect(response.ok()).toBe(true);
      const body = await response.json();
      expect(body.code).toBe(0);
      expect(body.data.services.search.provider).toBe(provider);
    }
    await input.fill('   ');
    await expect(save).toBeDisabled();
    // Synthetic settings only. Never probe the third-party provider.
    await input.fill('daily-workspace-fixture');
    await saveProvider('deepseek');
    await expect(input).toHaveValue('');
    await expect(input).toHaveAttribute(
      'placeholder',
      'Leave empty to keep it',
    );
    await input.fill('discarded-draft');
    await page.reload();
    await expect(search.getByRole('combobox')).toHaveText('DeepSeek');
    await expect(input).toHaveValue('');
    await expect(save).toBeDisabled();
    const current = async () =>
      (await api(request, 'GET', path)).services.search;
    expect(await current()).toEqual({ provider: 'deepseek', api_key: '***' });
    await chooseService(page, 'search', 'LangBot Space');
    await saveProvider('space');
    await expect(save).toBeDisabled();
    expect(await current()).toEqual({ provider: 'space', api_key: '***' });
    await page.reload();
    await expect(search.getByRole('combobox')).toHaveText('LangBot Space');
    await expect(input).toHaveCount(0);
    expect(probes).toEqual([]);
  } finally {
    await api(request, 'PUT', path, initial);
  }
});

test('report a disabled search service locally without changing the saved provider', async ({
  page,
  request,
}) => {
  // Daily disables the instance models service. Core rejects the probe before
  // obtaining a gateway or forwarding any search.
  const path = servicesPath + '/search';
  const initial = await api(request, 'GET', path);
  expect(initial.services.search.provider).toBe('space');
  await openApp(page, servicesPage);
  const panel = page.getByTestId('workspace-services-search');
  await expect(panel.getByRole('combobox')).toHaveText('LangBot Space');
  const testConnection = panel.getByRole('button', { name: 'Test' });
  const start = new Date();
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' && r.url().endsWith(path + '/test'),
    ),
    testConnection.click(),
  ]);
  expect(response.status()).toBe(503);
  const body = await response.json();
  expect(body.code).toBe('web_search_disabled');
  const end = new Date();
  await expect(page.getByText(body.msg, { exact: true })).toBeVisible();
  await expect(testConnection).toBeEnabled();
  await expect(panel.getByRole('button', { name: 'Save' })).toBeDisabled();
  await expect(panel.getByLabel('Search service is working')).toHaveCount(0);
  expect(await api(request, 'GET', path)).toEqual(initial);
  recordExpectedLogs(
    start,
    end,
    'Core returned the asserted web_search_disabled 503 on the saved search probe.',
    [
      'core|CORE.HTTP|access||POST /api/v1/workspaces/current/services/search/test 5xx',
    ],
  );
});

test('show a connected plugin runtime and a disabled Box without querying sandbox sessions', async ({
  page,
  request,
}) => {
  const get = (path: string) => api(request, 'GET', '/api/v1/' + path);
  expect(await get('system/status/plugin-system')).toMatchObject({
    is_enable: true,
    is_connected: true,
  });
  expect(await get('box/runtime-status')).toMatchObject({
    enabled: false,
    available: false,
    hidden: false,
  });
  const sessions: string[] = [];
  page.on('request', (r) => {
    if (new URL(r.url()).pathname === '/api/v1/box/sessions')
      sessions.push(r.method());
  });
  await openApp(page, '/home/monitoring');
  const card = page
    .locator('[data-slot="card"]')
    .filter({ hasText: 'Plugin Runtime' });
  await expect(card).toContainText('Box Runtime');
  const [refresh] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith('/api/v1/box/runtime-status')),
    card.getByRole('button').click(),
  ]);
  expect((await refresh.json()).data).toMatchObject({
    enabled: false,
    available: false,
  });
  const detail = page.getByRole('dialog', { name: 'System Status' });
  await expect(detail.getByText('Connected', { exact: true })).toBeVisible();
  await expect(detail.getByText('Disabled', { exact: true })).toBeVisible();
  await expect(detail).toContainText('Box sandbox is disabled in config');
  await expect(detail).not.toContainText('Disconnected');
  expect(sessions).toEqual([]);
});

test('carry a linked processor into token statistics and drop it when filters reset', async ({
  page,
}) => {
  const statistics = (selected: boolean) =>
    page.waitForResponse((r) => {
      const url = new URL(r.url());
      return (
        url.pathname === '/api/v1/monitoring/token-statistics' &&
        url.searchParams.has('pipelineId') === selected
      );
    });
  await openApp(page, '/home/monitoring?pipelineId=' + pipelineId);
  const tab = page.getByRole('tab', { name: 'Token Monitoring' });
  const [linked] = await Promise.all([statistics(true), tab.click()]);
  const params = new URL(linked.url()).searchParams;
  expect(params.getAll('pipelineId')).toEqual([pipelineId]);
  expect(params.get('bucket')).toBe('hour');
  // The installed QA runner echoes locally. It does not issue model calls.
  const empty = {
    code: 0,
    data: {
      bucket: 'hour',
      summary: { total_calls: 0, total_tokens: 0 },
      by_model: [],
      timeseries: [],
    },
  };
  expect(await linked.json()).toMatchObject(empty);
  const message = page.getByText('No token usage in the selected time range');
  await expect(message).toBeVisible();
  const [all] = await Promise.all([
    statistics(false),
    page.getByRole('button', { name: 'Reset Filters', exact: true }).click(),
  ]);
  expect(await all.json()).toMatchObject(empty);
  await expect(page).toHaveURL(/\/home\/monitoring$/);
  await expect(message).toBeVisible();
});
