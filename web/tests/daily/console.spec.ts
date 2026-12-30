import { createServer } from 'node:http';
import { chooseWizardScenario } from '../e2e/fixtures/wizard';
import { expect, test, type APIRequestContext, type Page } from './observed';
import {
  api,
  openApp,
  pipelineId,
  restartCore,
  duringCoreOutage,
} from './stack';

const runner = 'plugin:e2e/agent-runner-qa/default';
const endpoint = (id: string) => `/api/v1/pipelines/${id}`;
const save = (page: Page) =>
  page.getByRole('button', { name: 'Save', exact: true });
const prefix = (page: Page) =>
  page
    .getByRole('region', { name: 'Configuration', exact: true })
    .getByRole('textbox');

async function copy(request: APIRequestContext) {
  const { uuid } = await api(
    request,
    'POST',
    endpoint(pipelineId) + '/copy',
    {},
  );
  expect(uuid).toBeTruthy();
  expect(uuid).not.toBe(pipelineId);
  return uuid as string;
}

async function editor(page: Page, id: string) {
  await openApp(page, `/home/pipelines?id=${id}`);
  await expect(prefix(page)).toHaveValue('e2e echo');
}

async function checkSaved(
  request: APIRequestContext,
  id: string,
  value: string,
) {
  const { pipeline } = await api(request, 'GET', endpoint(id));
  expect(pipeline.config.ai.runner_config[runner]).toEqual({
    prefix: value,
    hidden: { keep: [null, false, '  raw  '] },
  });
}

async function commit(page: Page, id: string) {
  const result = page.waitForResponse(
    (r) => r.request().method() === 'PUT' && r.url().endsWith(endpoint(id)),
  );
  await save(page).click();
  expect((await (await result).json()).code).toBe(0);
}

async function chat(page: Page, text: string, expected: string) {
  const input = page.getByPlaceholder('Send Private Chat message...');
  await expect(input).toBeEnabled({ timeout: 20_000 });
  await input.fill(text);
  await input.press('Enter');
  await expect(
    page.getByText(`${expected}: ${text}`, { exact: true }),
  ).toBeVisible({ timeout: 20_000 });
}

// This is the only group that leaves onboarding to the browser. Finish it
// before opening any workbench links in this single-worker stack.
test('cancel the first wizard exit then skip once and return to bot setup after reload', async ({
  page,
  request,
}) => {
  const info = () => api(request, 'GET', '/api/v1/system/info');
  const chats = await chatIds(request);
  expect((await info()).wizard_status).toBe('none');
  const writes: string[] = [];
  page.on('request', (req) => {
    if (
      req.method() === 'POST' &&
      req.url().endsWith('/api/v1/system/wizard/completed')
    ) {
      writes.push(req.postDataJSON().status);
    }
  });
  await openApp(page, '/home');
  await expect(page).toHaveURL(/\/wizard$/);
  const skip = page.getByRole('button', { name: 'Skip', exact: true });
  const dialog = page.getByRole('dialog', { name: 'Skip' });
  await skip.click();
  await dialog.getByRole('button', { name: 'Previous' }).click();
  await expect(dialog).toHaveCount(0);
  expect(writes).toEqual([]);
  expect((await info()).wizard_status).toBe('none');
  await skip.click();
  await dialog.getByRole('button', { name: 'OK', exact: true }).click();
  await expect(page).toHaveURL('/home/bots');
  expect(await info()).toMatchObject({
    wizard_status: 'skipped',
    wizard_progress: {
      step: 0,
      created_bot_uuid: null,
      created_pipeline_uuid: null,
    },
  });
  await page.reload();
  await expect(page).toHaveURL('/home/bots');
  await expect(page.getByTestId('start-bot')).toBeVisible();
  expect(writes).toEqual(['skipped']);
  expect(await chatIds(request)).toEqual(chats);
});

test('a desktop launch opens the bot workbench without a second sign-in', async ({
  page,
}) => {
  // Start in a clean browser without the authenticated openApp fixture.
  await page.addInitScript(() =>
    localStorage.setItem('langbot_language', 'en-US'),
  );
  const redeemed = page.waitForResponse(
    (r) => new URL(r.url()).pathname === '/api/v1/user/launcher-session/redeem',
  );
  await page.goto(
    '/auth/launcher?code=' + process.env.LANGBOT_TEST_LAUNCH_CODE,
  );
  expect((await redeemed).status()).toBe(200);
  await expect(page).toHaveURL('/home/bots');
  await expect(page.getByTestId('start-bot')).toBeVisible();
  await page.reload();
  await expect(page).toHaveURL('/home/bots');
  await expect(page.getByTestId('start-bot')).toBeVisible();
});

test('retry after a backend outage restores the bookmarked pipeline', async ({
  page,
  context,
}) => {
  const target = '/home/pipelines?id=' + pipelineId;
  await openApp(page, '/backend-unavailable');
  await page.evaluate((url) => {
    sessionStorage.setItem('langbot_backend_unavailable_return_to', url);
  }, target);
  const retry = page.getByRole('button', { name: 'Retry', exact: true });
  await expect(retry).toBeVisible();
  await context.setOffline(true);
  try {
    await retry.click();
    await expect(page.getByText(/Still cannot connect/)).toBeVisible();
    await expect(page).toHaveURL('/backend-unavailable');
  } finally {
    await context.setOffline(false);
  }
  await retry.click();
  await expect(page).toHaveURL(target);
  await expect(prefix(page)).toHaveValue('e2e echo');
  await chat(page, 'after retry', 'e2e echo');
});

test('local account can start the workspace tour, open the dashboard and navigate to a chat', async ({
  page,
}) => {
  await page.addInitScript(() =>
    localStorage.setItem('langbot_language', 'en-US'),
  );
  await page.goto('/login');
  await page.getByPlaceholder('Enter email address').fill('admin@langbot.test');
  await page.getByPlaceholder('Enter password').fill('admin');
  await page.getByRole('button', { name: 'Login with password' }).click();
  await expect(page).toHaveURL('/home/bots');
  await expect(page.getByTestId('start-bot')).toBeVisible();
  const guide = page.getByTestId('sidebar-guide');
  await expect(guide).toHaveCount(0);
  await page.getByRole('button', { name: /admin@langbot\.test/i }).click();
  await page.getByRole('menuitem', { name: 'Workspace tour' }).click();
  await guide
    .getByRole('dialog', { name: 'Review activity' })
    .getByRole('button', { name: 'Skip' })
    .click();
  await expect(guide).toHaveCount(0);

  // The dashboard labels are visible before the corresponding data loads.
  const dashboard = ['data', 'executions', 'feedback', 'feedback/stats'].map(
    (path) =>
      page.waitForResponse(
        (response) =>
          new URL(response.url()).pathname === '/api/v1/monitoring/' + path,
      ),
  );
  await page.getByRole('button', { name: 'Dashboard' }).click();
  await expect(page).toHaveURL('/home/monitoring');
  await expect(page.getByText('Execution Success Rate').first()).toBeVisible();
  for (const response of await Promise.all(dashboard)) {
    expect((await response.json()).code).toBe(0);
  }
  await page.goto(`/home/pipelines?id=${pipelineId}`);
  await expect(prefix(page)).toHaveValue('e2e echo');
  await chat(page, 'first signed in turn', 'e2e echo');
});

test('offline save leaves the live pipeline intact and retry applies the draft', async ({
  page,
  request,
  context,
}) => {
  const id = await copy(request);
  await editor(page, id);
  await prefix(page).fill('offline edit');
  const failed = page.waitForEvent(
    'requestfailed',
    (r) => r.method() === 'PUT' && r.url().endsWith(endpoint(id)),
  );
  await context.setOffline(true);
  try {
    await save(page).click();
    await failed;
    await expect(page.getByText(/Save failed/).first()).toBeVisible();
    await expect(prefix(page)).toHaveValue('offline edit');
    await checkSaved(request, id, 'e2e echo');
  } finally {
    await context.setOffline(false);
  }
  await commit(page, id);
  await checkSaved(request, id, 'offline edit');
  await page.reload();
  await expect(prefix(page)).toHaveValue('offline edit');
  await chat(page, 'retry', 'offline edit');
});

test('two operators save copies concurrently and each chat uses its own configuration', async ({
  browser,
  request,
  page,
}) => {
  const second = await browser.newPage();
  try {
    const left = await copy(request);
    const right = await copy(request);
    expect(left).not.toBe(right);
    await Promise.all([editor(page, left), editor(second, right)]);
    await prefix(page).fill('west');
    await prefix(second).fill('east');
    await Promise.all([commit(page, left), commit(second, right)]);
    await Promise.all([
      checkSaved(request, left, 'west'),
      checkSaved(request, right, 'east'),
    ]);
    await Promise.all([page.reload(), second.reload()]);
    await expect(prefix(page)).toHaveValue('west');
    await expect(prefix(second)).toHaveValue('east');
    await Promise.all([
      chat(page, 'same message', 'west'),
      chat(second, 'same message', 'east'),
    ]);
    await expect(
      page.getByText('east: same message', { exact: true }),
    ).toHaveCount(0);
    await expect(
      second.getByText('west: same message', { exact: true }),
    ).toHaveCount(0);
    await checkSaved(request, pipelineId, 'e2e echo');
  } finally {
    await second.close();
  }
});

test('an unsaved edit cannot affect a second browser or survive a discarded draft', async ({
  browser,
  page,
  request,
}) => {
  const id = await copy(request);
  await editor(page, id);
  await prefix(page).fill('draft only');
  const other = await browser.newPage();
  try {
    await editor(other, id);
    await chat(other, 'published', 'e2e echo');
    await page.reload();
    await expect(prefix(page)).toHaveValue('e2e echo');
    await checkSaved(request, id, 'e2e echo');
    await chat(page, 'after discard', 'e2e echo');
  } finally {
    await other.close();
  }
});

test('restart retains concurrent saves and reconnects two live debug sessions', async ({
  browser,
  page,
  request,
}) => {
  const left = await copy(request);
  const right = await copy(request);
  const other = await browser.newPage();
  try {
    await Promise.all([editor(page, left), editor(other, right)]);
    await prefix(page).fill('oak');
    await prefix(other).fill('pine');
    await Promise.all([commit(page, left), commit(other, right)]);
    await Promise.all([
      chat(page, 'before A', 'oak'),
      chat(other, 'before B', 'pine'),
    ]);
    await restartCore();
    await Promise.all([
      checkSaved(request, left, 'oak'),
      checkSaved(request, right, 'pine'),
    ]);
    await Promise.all([
      chat(page, 'after A', 'oak'),
      chat(other, 'after B', 'pine'),
    ]);
    await expect(page.getByText('pine: after B', { exact: true })).toHaveCount(
      0,
    );
    await expect(other.getByText('oak: after A', { exact: true })).toHaveCount(
      0,
    );
    await checkSaved(request, pipelineId, 'e2e echo');
  } finally {
    await other.close();
  }
});

test('a failed save during a Core crash is not published until explicit retry', async ({
  page,
  request,
  browser,
}) => {
  const id = await copy(request);
  const reader = await browser.newPage();
  try {
    await Promise.all([editor(page, id), editor(reader, id)]);
    await prefix(page).fill('after recovery');
    await duringCoreOutage(async () => {
      const failed = page.waitForResponse(
        (r) => r.request().method() === 'PUT' && r.url().endsWith(endpoint(id)),
      );
      await save(page).click();
      expect((await failed).status()).toBeGreaterThanOrEqual(500);
      await expect(page.getByText(/Save failed/).first()).toBeVisible();
      await expect(prefix(page)).toHaveValue('after recovery');
    });
    await checkSaved(request, id, 'e2e echo');
    await reader.reload();
    await expect(prefix(reader)).toHaveValue('e2e echo');
    await chat(reader, 'before retry', 'e2e echo');
    await expect(prefix(page)).toHaveValue('after recovery');
    await commit(page, id);
    await checkSaved(request, id, 'after recovery');
    await reader.reload();
    await expect(prefix(reader)).toHaveValue('after recovery');
    await chat(reader, 'after retry', 'after recovery');
  } finally {
    await reader.close();
  }
});

test('an initialized instance returns to sign-in and can leave password recovery without changes', async ({
  page,
}) => {
  await page.addInitScript(() =>
    localStorage.setItem('langbot_language', 'en-US'),
  );
  const writes: string[] = [];
  page.on('request', (r) => {
    const path = new URL(r.url()).pathname;
    if (
      r.method() === 'POST' &&
      ['/api/v1/user/init', '/api/v1/user/reset-password'].includes(path)
    ) {
      writes.push(path);
    }
  });
  const initialized = page.waitForResponse(
    (r) =>
      r.url().endsWith('/api/v1/user/init') && r.request().method() === 'GET',
  );
  await page.goto('/register');
  expect((await (await initialized).json()).data.initialized).toBe(true);
  await expect(page).toHaveURL('/login');
  await page.getByRole('link', { name: 'Forgot Password?' }).click();
  await expect(page).toHaveURL('/reset-password');
  await expect(page.getByPlaceholder('Enter recovery key')).toBeVisible();
  await page.getByRole('button', { name: 'Authenticator' }).click();
  await expect(page.getByPlaceholder('Enter 6-digit code')).toBeVisible();
  await expect(page.getByPlaceholder('Enter recovery key')).toHaveCount(0);
  await page.getByRole('link', { name: 'Back to Login' }).click();
  await expect(page).toHaveURL('/login');
  await expect(
    page.getByRole('button', { name: 'Login with password' }),
  ).toBeVisible();
  expect(writes).toEqual([]);
});

test('an invited viewer returns to a bookmarked pipeline through workspace selection', async ({
  page,
  request,
}) => {
  const { workspace } = await api(request, 'GET', '/api/v1/workspaces/current');
  const email = 'bookmarks@langbot.test';
  const password = crypto.randomUUID();
  const invitation = await api(
    request,
    'POST',
    `/api/v1/workspaces/${workspace.uuid}/invitations`,
    { email, role: 'viewer' },
  );
  // Use the invitee's browser for registration, sign-in and workspace bootstrap.
  await page.addInitScript(() => {
    localStorage.setItem('langbot_language', 'en-US');
    localStorage.setItem('langbot_sidebar_guide_v1', 'completed');
    localStorage.setItem('langbot_pipeline_setup_guide_v1', 'completed');
  });
  await page.goto('/invitations/accept#token=' + invitation.token);
  await page.locator('#invite-email').fill(email);
  await page.locator('#invite-password').fill(password);
  await page.locator('#invite-password-confirm').fill(password);
  await page.getByRole('button', { name: 'Create account and accept' }).click();
  await expect(page).toHaveURL(/\/login\?invitation=1$/);
  await page.getByPlaceholder('Enter email address').fill(email);
  await page.getByPlaceholder('Enter password').fill(password);
  await page.getByRole('button', { name: 'Login with password' }).click();
  await expect(page).toHaveURL('/home/bots');

  const bookmark = '/home/pipelines?id=' + pipelineId;
  const bootstrap = page.waitForResponse((r) =>
    r.url().endsWith('/api/v1/workspaces/bootstrap'),
  );
  await page.goto(
    '/workspaces/select?returnTo=' + encodeURIComponent(bookmark),
  );
  expect((await (await bootstrap).json()).data.workspaces).toMatchObject([
    {
      workspace: { uuid: workspace.uuid },
      membership: { email, role: 'viewer' },
    },
  ]);
  await expect(page).toHaveURL(bookmark);
  await expect(prefix(page)).toHaveValue('e2e echo');
  await expect(prefix(page)).not.toBeEditable();
  await expect(
    page.getByRole('button', { name: 'Edit basic information' }),
  ).toHaveCount(0);
});

test('reload a wizard draft and skip setup without duplicating the disabled bot or chat', async ({
  page,
  request,
}) => {
  const bots = '/api/v1/platform/bots';
  const chats = '/api/v1/pipelines';
  const ids = async (path: string, key: string) => {
    const result = await api(request, 'GET', path);
    return result[key].map((item: { uuid: string }) => item.uuid).sort();
  };
  const originalBots = await ids(bots, 'bots');
  const originalChats = await ids(chats, 'pipelines');
  const advance = async (label: string, step: number) => {
    const saved = page.waitForResponse(
      (r) =>
        r.request().method() === 'PUT' &&
        r.url().endsWith('/api/v1/system/wizard/progress') &&
        r.request().postDataJSON().step === step,
    );
    await page.getByRole('button', { name: label, exact: true }).click();
    expect((await (await saved).json()).code).toBe(0);
    return (await api(request, 'GET', '/api/v1/system/info')).wizard_progress;
  };
  const create = 'Confirm, Create Bot';
  const setup = page.getByRole('heading', { name: 'Configure Your Bot' });
  await openApp(page, '/wizard');
  await chooseWizardScenario(page, 'companion');
  await page.getByRole('button', { name: 'HTTP Bot', exact: true }).click();
  const draft = await advance(create, 2);
  expect(draft).toMatchObject({
    flow: 'scenarios',
    selected_scenario: 'companion',
    step: 2,
    selected_adapter: 'http_bot',
    created_bot_uuid: expect.any(String),
    created_pipeline_uuid: expect.any(String),
    bot_saved: false,
  });
  await expect(setup).toBeVisible();
  await page.reload();
  await expect(setup).toBeVisible();
  expect((await advance('Previous', 1)).step).toBe(1);
  expect(await advance(create, 2)).toMatchObject(draft);
  await expect(setup).toBeVisible();
  await page.getByRole('button', { name: 'Skip', exact: true }).click();
  await page
    .getByRole('dialog', { name: 'Skip' })
    .getByRole('button', { name: 'OK' })
    .click();
  await expect(page).toHaveURL('/home/bots');
  expect(
    (await api(request, 'GET', '/api/v1/system/info')).wizard_progress,
  ).toMatchObject({
    step: 0,
    created_bot_uuid: null,
    created_pipeline_uuid: null,
  });
  const { created_bot_uuid: botId, created_pipeline_uuid: chatId } = draft;
  expect(await ids(bots, 'bots')).toEqual([...originalBots, botId].sort());
  expect(await ids(chats, 'pipelines')).toEqual(
    [...originalChats, chatId].sort(),
  );
  const { bot } = await api(request, 'GET', bots + '/' + botId);
  expect(bot.enable).toBe(false);
  expect(bot.event_bindings).toMatchObject(
    ['person', 'group'].map((type) => ({
      event_pattern: 'message.received',
      target_type: 'pipeline',
      target_uuid: chatId,
      filters: expect.arrayContaining([
        { field: 'chat_type', operator: 'eq', value: type },
      ]),
    })),
  );
});

async function returnFromSpaceCallback(
  page: Page,
  query: string,
  reason: string,
) {
  await page.addInitScript(() =>
    localStorage.setItem('langbot_language', 'en-US'),
  );
  const exchanges: string[] = [];
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith('/api/v1/user/space/')) exchanges.push(path);
  });
  await page.goto('/auth/space/callback' + query);
  await expect(page.getByText('Login Failed', { exact: true })).toBeVisible();
  await expect(page.getByText(reason, { exact: true })).toBeVisible();
  const capabilities = page.waitForResponse((r) =>
    r.url().endsWith('/api/v1/user/account-info'),
  );
  await page
    .getByRole('button', { name: 'Back to Login', exact: true })
    .click();
  await expect(page).toHaveURL('/login');
  expect(await (await capabilities).json()).toMatchObject({
    code: 0,
    data: { initialized: true, password_login_enabled: true },
  });
  await expect(
    page.getByRole('button', { name: 'Login with password', exact: true }),
  ).toBeEnabled();
  expect(exchanges).toEqual([]);
}

test('a cancelled Space login explains the cancellation and returns to local sign-in', async ({
  page,
}) => {
  await returnFromSpaceCallback(
    page,
    '?error=access_denied&error_description=Sign-in+cancelled',
    'Sign-in cancelled',
  );
});

test('an incomplete Space callback offers local sign-in without an exchange', async ({
  page,
}) => {
  await returnFromSpaceCallback(page, '', 'Missing authorization code');
});

test('rename a chat without publishing pending runner edits', async ({
  page,
  request,
}) => {
  const id = await copy(request);
  await editor(page, id);
  await prefix(page).fill('night shift');
  await page.getByRole('button', { name: 'Edit basic information' }).click();
  const dialog = page.getByRole('dialog', { name: 'Edit basic information' });
  const name = dialog.getByLabel('Name', { exact: true });
  const submit = dialog.getByRole('button', { name: 'Save', exact: true });
  await name.fill('   ');
  await submit.click();
  await expect(name).toHaveAttribute('aria-invalid', 'true');
  await name.fill('  Dispatch 北区  ');
  await dialog
    .getByLabel('Description', { exact: true })
    .fill('  Night desk  ');
  await submit.click();
  await expect(dialog).toHaveCount(0);
  const read = async () => (await api(request, 'GET', endpoint(id))).pipeline;
  const basic = { name: 'Dispatch 北区', description: 'Night desk' };
  expect(await read()).toMatchObject(basic);
  await checkSaved(request, id, 'e2e echo');
  await expect(prefix(page)).toHaveValue('night shift');
  await commit(page, id);
  await page.reload();
  await expect(
    page.getByRole('heading', { name: /Dispatch 北区/ }),
  ).toBeVisible();
  expect(await read()).toMatchObject(basic);
  await checkSaved(request, id, 'night shift');
  await chat(page, 'arrival', 'night shift');
});

async function manageChat(page: Page, id: string) {
  await editor(page, id);
  const manage = page.locator('[data-policy-setting="manage"]');
  await manage.getByRole('button', { name: /^Manage/ }).click();
  return manage;
}

async function chatIds(request: APIRequestContext) {
  const { pipelines }: { pipelines: { uuid: string }[] } = await api(
    request,
    'GET',
    '/api/v1/pipelines',
  );
  return pipelines.map((p) => p.uuid).sort();
}

test('cancel chat duplication then copy the saved configuration exactly once', async ({
  page,
  request,
}) => {
  const source = await copy(request);
  const before = await chatIds(request);
  const manage = await manageChat(page, source);
  const duplicate = manage.getByRole('button', { name: 'Copy', exact: true });
  const dialog = page.getByRole('dialog', { name: 'Confirm Copy' });
  await duplicate.click();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toHaveCount(0);
  expect(await chatIds(request)).toEqual(before);
  await duplicate.click();
  const [copied] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' &&
        r.url().endsWith(endpoint(source) + '/copy'),
    ),
    dialog.getByRole('button', { name: 'Confirm', exact: true }).click(),
  ]);
  const payload = await copied.json();
  expect(payload.code).toBe(0);
  const id = payload.data.uuid as string;
  expect(before).not.toContain(id);
  await expect(page).toHaveURL('/home/pipelines');
  expect(await chatIds(request)).toEqual([...before, id].sort());
  const original = (await api(request, 'GET', endpoint(source))).pipeline;
  expect((await api(request, 'GET', endpoint(id))).pipeline).toMatchObject({
    name: original.name + ' (Copy)',
    is_default: false,
  });
  await editor(page, id);
  await prefix(page).fill('copy only');
  await commit(page, id);
  await chat(page, 'new route', 'copy only');
  await checkSaved(request, source, 'e2e echo');
});

test('cancel and confirm chat deletion without touching the remaining conversations', async ({
  page,
  request,
}) => {
  const before = await chatIds(request);
  const target = await copy(request);
  const manage = await manageChat(page, target);
  const remove = manage.getByRole('button', { name: 'Delete', exact: true });
  const dialog = page.getByRole('dialog', { name: 'Confirm Delete' });
  await remove.click();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toHaveCount(0);
  await checkSaved(request, target, 'e2e echo');
  await remove.click();
  await dialog.getByRole('button', { name: 'Confirm Delete' }).click();
  await expect(page).toHaveURL('/home/pipelines');
  expect(await chatIds(request)).toEqual(before);
  await editor(page, pipelineId);
  await chat(page, 'after removal', 'e2e echo');
});

async function saveChatTools(
  page: Page,
  id: string,
  action: () => Promise<void>,
) {
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'PUT' &&
        r.url().endsWith(endpoint(id) + '/extensions'),
    ),
    action(),
  ]);
  expect((await response.json()).code).toBe(0);
}

test('save reminder and plugin preferences independently of the runner draft', async ({
  page,
  request,
}) => {
  const id = await copy(request);
  const tools = (uuid: string) =>
    api(request, 'GET', endpoint(uuid) + '/extensions');
  const original = await tools(pipelineId);
  await editor(page, id);
  await prefix(page).fill('draft only');
  const open = page.getByTestId('chat-manage-tools');
  await open.click();
  const panel = page.getByRole('dialog', { name: 'Tools', exact: true });
  const reminders = panel.getByRole('switch', { name: 'Can set reminders' });
  const plugins = panel.getByRole('switch', { name: 'Enable All Plugins' });
  await expect(reminders).toBeChecked();
  await saveChatTools(page, id, () => reminders.click());
  await saveChatTools(page, id, () => plugins.click());
  expect(await tools(id)).toMatchObject({
    allow_reminders: false,
    enable_all_plugins: !original.enable_all_plugins,
    enable_all_mcp_servers: original.enable_all_mcp_servers,
    enable_all_skills: original.enable_all_skills,
  });
  await checkSaved(request, id, 'e2e echo');
  await page.reload();
  await expect(prefix(page)).toHaveValue('e2e echo');
  await open.click();
  await expect(reminders).not.toBeChecked();
  await expect(plugins).toBeChecked({ checked: !original.enable_all_plugins });
  expect(await tools(pipelineId)).toMatchObject({
    allow_reminders: true,
    enable_all_plugins: original.enable_all_plugins,
  });
});

test('cancel a skill selection and enable only one skill on the chosen chat', async ({
  page,
  request,
}) => {
  const id = await copy(request);
  for (const name of ['parcel-route', 'return-route']) {
    await api(request, 'POST', '/api/v1/skills', {
      name,
      display_name: name,
      description: 'Shipping',
      instructions: 'Follow ' + name,
    });
  }
  const read = () => api(request, 'GET', endpoint(id) + '/extensions');
  await editor(page, id);
  const open = page.getByTestId('chat-manage-tools');
  await open.click();
  const panel = page.getByRole('dialog', { name: 'Tools', exact: true });
  const all = panel.getByRole('switch', { name: 'Enable All Skills' });
  if ((await read()).enable_all_skills)
    await saveChatTools(page, id, () => all.click());
  const add = panel.getByRole('button', { name: 'Add Skill' });
  const picker = page.getByRole('dialog', { name: 'Select Skills' });
  await add.click();
  await picker.getByText('return-route', { exact: true }).click();
  await picker.getByRole('button', { name: 'Cancel' }).click();
  await expect(picker).toHaveCount(0);
  expect((await read()).bound_skills).toEqual([]);
  await add.click();
  await picker.getByText('parcel-route', { exact: true }).click();
  await saveChatTools(page, id, () =>
    picker.getByRole('button', { name: 'Confirm' }).click(),
  );
  await page.reload();
  await open.click();
  await expect(panel.getByText('parcel-route', { exact: true })).toBeVisible();
  await expect(panel.getByText('return-route', { exact: true })).toHaveCount(0);
  expect(await read()).toMatchObject({
    enable_all_skills: false,
    bound_skills: ['parcel-route'],
  });
  expect(
    (await api(request, 'GET', endpoint(pipelineId) + '/extensions'))
      .bound_skills,
  ).toEqual([]);
});

test('restrict plugin tools on a copy then grant only the selected tool provider', async ({
  page,
  request,
}) => {
  const id = await copy(request);
  // The QA Runner also supplies a tool. A successful completion alone
  // cannot prove whether the tool was discovered or actually invoked.
  const probe = async (target: string, allowed: boolean) => {
    const run = await api(request, 'POST', endpoint(target) + '/run', {
      message: 'boundary probe from the chat tools panel',
    });
    expect(run.status).toBe('completed');
    const reply = JSON.parse(run.reply);
    expect(reply.tool_denied).toBe(!allowed);
    expect(
      reply.tool_names.some((name: string) =>
        name.includes('qa_boundary_tool'),
      ),
    ).toBe(allowed);
    expect(reply.tool_result.includes('QA_TOOL_EXECUTED')).toBe(allowed);
  };
  await probe(id, true);
  await editor(page, id);
  const open = page.getByTestId('chat-manage-tools');
  await open.click();
  const panel = page.getByRole('dialog', { name: 'Tools', exact: true });
  const all = panel.getByRole('switch', { name: 'Enable All Plugins' });
  await expect(all).toBeChecked();
  await saveChatTools(page, id, () => all.click());
  await probe(id, false);
  await probe(pipelineId, true);
  await panel.getByRole('button', { name: 'Add Plugin' }).click();
  const picker = page.getByRole('dialog', { name: 'Select Plugins' });
  await picker.getByText('agent-runner-qa', { exact: true }).click();
  await saveChatTools(page, id, () =>
    picker.getByRole('button', { name: 'Confirm', exact: true }).click(),
  );
  await page.reload();
  await open.click();
  await expect(all).not.toBeChecked();
  await expect(
    panel.getByText('agent-runner-qa', { exact: true }),
  ).toBeVisible();
  expect(await api(request, 'GET', endpoint(id) + '/extensions')).toMatchObject(
    {
      enable_all_plugins: false,
      bound_plugins: [{ author: 'e2e', name: 'agent-runner-qa' }],
    },
  );
  await probe(id, true);
  await checkSaved(request, id, 'e2e echo');
});

test('opening plugin debug information preserves the installed extension filter', async ({
  page,
}) => {
  await openApp(page, '/home/extensions');
  const search = page.getByRole('textbox', {
    name: 'Search installed extensions',
  });
  const cards = page.locator('[data-slot="card"]');
  await search.fill('RUNNER-QA');
  await expect(cards).toHaveCount(1);
  await expect(cards).toContainText('Runner QA');
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith('/api/v1/plugins/debug-info')),
    page.getByRole('button', { name: 'Debug Info' }).click(),
  ]);
  const { code, data } = await response.json();
  expect(code).toBe(0);
  const address = page.getByRole('textbox', { name: 'Debug URL' });
  await expect(address).toHaveJSProperty('readOnly', true);
  await expect(address).toHaveValue(data.debug_url);
  await page.keyboard.press('Escape');
  await expect(address).toHaveCount(0);
  await expect(search).toHaveValue('RUNNER-QA');
  await expect(cards).toContainText('Runner QA');
});

async function openFeedback(page: Page) {
  await openApp(page, '/home');
  await page.getByRole('button', { name: /admin@langbot\.test/i }).click();
  await page.getByRole('menuitem', { name: 'Feedback', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'User Feedback' });
  await expect(dialog).toBeVisible();
  return dialog;
}

const imageFile = (name: string) => ({
  name,
  mimeType: 'image/png',
  buffer: Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aX1sAAAAASUVORK5CYII=',
    'base64',
  ),
});

test('feedback rejects oversized images and reuses a removed attachment slot', async ({
  page,
}) => {
  const dialog = await openFeedback(page);
  const upload = dialog.locator('input[type=file]');
  await upload.setInputFiles({
    ...imageFile('large.png'),
    buffer: Buffer.alloc(1024 * 1024 + 1),
  });
  await expect(page.getByText('Each image must be under 1MB')).toBeVisible();
  await expect(dialog.getByRole('img')).toHaveCount(0);
  await upload.setInputFiles(
    ['one.png', 'two.png', 'three.png', 'extra.png'].map(imageFile),
  );
  const files = dialog.getByRole('img');
  await expect(files).toHaveCount(3);
  await expect(dialog.getByAltText('extra.png')).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Remove image' }).nth(1).click();
  await upload.setInputFiles(imageFile('new.png'));
  await expect(files).toHaveCount(3);
  expect(
    await files.evaluateAll((nodes) =>
      nodes.map((node) => node.getAttribute('alt')),
    ),
  ).toEqual(['one.png', 'three.png', 'new.png']);
});

test('disabled telemetry rejects feedback locally and keeps the draft for correction', async ({
  page,
}) => {
  // The fixture disables telemetry and directs Space to a closed loopback
  // port. Core must decline the request without forwarding the content.
  const dialog = await openFeedback(page);
  const draft = dialog.getByRole('textbox');
  const send = dialog.getByRole('button', { name: 'Submit feedback' });
  await draft.fill('   ');
  await send.click();
  await expect(page.getByText('Please enter feedback first')).toBeVisible();
  const text = '  A synthetic example for the offline console  ';
  await draft.fill(text);
  const file = imageFile('draft.png');
  await dialog.locator('input[type=file]').setInputFiles(file);
  await expect(dialog.getByAltText(file.name)).toBeVisible();
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith('/api/v1/survey/feedback')),
    send.click(),
  ]);
  expect(response.request().postDataJSON()).toEqual({
    content: text.trim(),
    attachments: [
      {
        name: file.name,
        mime_type: file.mimeType,
        data_url: 'data:image/png;base64,' + file.buffer.toString('base64'),
      },
    ],
  });
  expect((await response.json()).code).toBe(6);
  await expect(
    page.getByText('Failed to submit feedback. Please try again later.'),
  ).toBeVisible();
  await expect(draft).toHaveValue(text);
  await expect(dialog.getByAltText(file.name)).toBeVisible();
  await expect(send).toBeEnabled();
});

test('resume the wizard and complete a real HTTP Bot test through the installed runner', async ({
  page,
  request,
}) => {
  const callbacks: { is_final: boolean }[] = [];
  const receiver = createServer(async (req, res) => {
    const chunks: Buffer[] = [];
    for await (const chunk of req) chunks.push(chunk);
    callbacks.push(JSON.parse(Buffer.concat(chunks).toString('utf8')));
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end('{}');
  });
  await new Promise<void>((resolve, reject) => {
    receiver.once('error', reject);
    receiver.listen(0, '127.0.0.1', resolve);
  });
  try {
    const address = receiver.address();
    if (!address || typeof address === 'string')
      throw new Error('Missing callback address');
    // A draft from before scenario selection used step 1 for bot setup.
    // Its installed QA runner must survive migration without marketplace setup.
    const bots = '/api/v1/platform/bots';
    const { uuid } = await api(request, 'POST', bots, {
      name: 'Wizard delivery',
      adapter: 'http_bot',
      enable: true,
      adapter_config: {
        signature_required: true,
        inbound_secret: crypto.randomUUID(),
        callback_url: 'http://127.0.0.1:' + address.port + '/reply',
      },
      event_bindings: [
        {
          id: 'desk',
          event_pattern: 'message.received',
          target_type: 'pipeline',
          target_uuid: pipelineId,
        },
      ],
    });
    await api(request, 'PUT', '/api/v1/system/wizard/progress', {
      step: 1,
      selected_adapter: 'http_bot',
      created_bot_uuid: uuid,
      created_pipeline_uuid: pipelineId,
      bot_saved: true,
      message_received: false,
      selected_runner: null,
    });
    await openApp(page, '/wizard');
    const send = page.getByRole('button', {
      name: 'Send Test Message',
      exact: true,
    });
    const input = page.getByRole('textbox', {
      name: 'Hello, this is a connection test message.',
    });
    const next = page.getByRole('button', { name: 'Next', exact: true });
    await expect(next).toBeDisabled();
    await input.fill('  ');
    await expect(send).toBeDisabled();
    const text = 'Delivery ETA 361';
    await input.fill('  ' + text + '  ');
    const [receipt] = await Promise.all([
      page.waitForResponse((r) =>
        r.url().endsWith(bots + '/' + uuid + '/test-inbound'),
      ),
      send.click(),
    ]);
    const { code, data } = await receipt.json();
    expect(code).toBe(0);
    expect(data.accepted_message_id).toBeTruthy();
    await expect
      .poll(() => callbacks.filter((item) => item.is_final), {
        timeout: 20_000,
      })
      .toMatchObject([
        {
          session_id: data.session_id,
          reply_to: data.accepted_message_id,
          message: [{ type: 'Plain', text: 'e2e echo: ' + text }],
        },
      ]);
    await expect(next).toBeEnabled({ timeout: 15_000 });
    await next.click();
    await page.getByRole('button', { name: 'Done', exact: true }).click();
    const progress = async () =>
      (await api(request, 'GET', '/api/v1/system/info')).wizard_progress;
    await expect.poll(progress).toMatchObject({
      flow: 'scenarios',
      selected_scenario: 'custom',
      step: 5,
      message_received: true,
      created_bot_uuid: uuid,
    });
    await page.reload();
    await page.getByTestId('wizard-test-chat').click();
    const trial = page.getByRole('dialog', { name: /Try a chat/ });
    await expect(trial.getByRole('textbox')).toHaveValue(
      'Hi! What can you help me with?',
    );
    await chat(page, 'try the saved chat', 'e2e echo');
    await page.keyboard.press('Escape');
    await expect(trial).toHaveCount(0);
    await page.getByRole('button', { name: 'Back to Workbench' }).click();
    await expect(page).toHaveURL('/home/bots');
    expect(await progress()).toMatchObject({
      step: 0,
      created_bot_uuid: null,
      created_pipeline_uuid: null,
    });
    expect(
      (await api(request, 'GET', bots + '/' + uuid)).bot.event_bindings,
    ).toMatchObject([{ target_uuid: pipelineId }]);
    expect(callbacks.filter((item) => item.is_final)).toHaveLength(1);
  } finally {
    await new Promise<void>((resolve) => receiver.close(() => resolve()));
  }
});
