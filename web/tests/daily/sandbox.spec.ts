import { expect, test, type Page } from './observed';
import { api, openApp, restartCore } from './stack';

const route = '/home?action=showExecutionEnvironmentSettings';
const workspace = '/api/v1/workspaces/current/sandbox';
const assistant = '/api/v1/assistant/sandbox';
const sessions = '/api/v1/box/sessions';
const commandTimeout = (page: Page) =>
  page.getByLabel('Command timeout (seconds)', { exact: true });
const assistantState = (page: Page) => api(page.request, 'GET', assistant);

async function openSandbox(page: Page, alreadyOpen = false) {
  await openApp(page, '/home/bots');
  // The assistant remembers its open state across page loads.
  if (!alreadyOpen) {
    await page
      .getByRole('button', { name: 'Ask assistant', exact: true })
      .click();
  }
  await page
    .getByRole('button', { name: 'Assistant sandbox', exact: true })
    .click();
  const panel = page.getByRole('dialog', { name: 'Assistant sandbox' });
  await expect(panel.getByRole('switch', { name: 'Enabled' })).toBeVisible();
  return panel;
}

test('monitoring lists no live Box sessions while an assistant directory sleeps', async ({
  page,
  request,
}) => {
  const status = await api(request, 'GET', '/api/v1/box/runtime-status');
  expect(status).toMatchObject({
    enabled: true,
    available: true,
    backend: { name: 'docker' },
  });
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(sessions)),
    openApp(page, '/home/monitoring'),
  ]);
  expect(await response.json()).toEqual(
    expect.objectContaining({ code: 0, data: [] }),
  );
  const card = page
    .locator('[data-slot="card"]')
    .filter({ hasText: 'Plugin Runtime' });
  await expect(card).toContainText('Box Runtime');
  expect(await assistantState(page)).toMatchObject({
    exists: true,
    awake: false,
  });
});

test('check a sandbox draft and reject a failed template probe without saving or starting sessions', async ({
  page,
  request,
}) => {
  const before = await api(request, 'GET', workspace);
  await openApp(page, route);
  const panel = page.getByRole('dialog');
  await panel.getByRole('radio', { name: /E2B/ }).click();
  await panel.getByLabel('API URL', { exact: true }).fill('http://127.0.0.1:9');
  await panel.locator('#e2b-sandbox-url').fill('http://127.0.0.1:9');
  await panel.getByLabel('Template', { exact: true }).fill('routing-draft');
  await panel.getByLabel('API Key', { exact: true }).fill('daily-stand-in');
  const [check] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(workspace + '/check')),
    panel.getByRole('button', { name: 'Check again' }).click(),
  ]);
  expect((await check.json()).data.backends).toContainEqual(
    expect.objectContaining({
      name: 'e2b',
      available: true,
      template_validated: false,
    }),
  );
  const [probe] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(workspace + '/test')),
    panel.getByRole('button', { name: 'Test connection', exact: true }).click(),
  ]);
  expect((await probe.json()).data.backends).toContainEqual(
    expect.objectContaining({
      name: 'e2b',
      available: false,
      reason: 'connection_failed',
    }),
  );
  await expect(
    panel.getByRole('button', { name: 'Save & switch to E2B' }),
  ).toBeDisabled();
  expect(await api(request, 'GET', workspace)).toEqual(before);
  expect(await api(request, 'GET', sessions)).toEqual([]);
});

test('save only a valid command timeout and reload it through Core restart', async ({
  page,
  request,
}) => {
  await openApp(page, route);
  await page.getByRole('button', { name: 'Customize', exact: true }).click();
  const save = page.getByRole('button', { name: 'Save changes', exact: true });
  await commandTimeout(page).fill('0');
  await expect(save).toBeDisabled();
  await commandTimeout(page).fill('7');
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) => r.request().method() === 'PUT' && r.url().endsWith(workspace),
    ),
    save.click(),
  ]);
  expect(response.request().postDataJSON().limits).toEqual({ timeout_sec: 7 });
  expect(await response.json()).toMatchObject({
    code: 0,
    data: { effective_backend: 'docker', limits: { timeout_sec: 7 } },
  });
  await page.goto('about:blank');
  await restartCore();
  await openApp(page, route);
  await page.getByRole('button', { name: 'Customize', exact: true }).click();
  await expect(commandTimeout(page)).toHaveValue('7');
  expect((await api(request, 'GET', workspace)).limits).toEqual({
    timeout_sec: 7,
  });
});

test('turn the assistant sandbox off and on without clearing sleeping files', async ({
  page,
}) => {
  const panel = await openSandbox(page);
  const enabled = panel.getByRole('switch', { name: 'Enabled' });
  await expect(enabled).toBeChecked();
  for (const value of [false, true]) {
    const [response] = await Promise.all([
      page.waitForResponse(
        (r) => r.url().endsWith(assistant) && r.request().method() === 'PUT',
      ),
      enabled.click(),
    ]);
    expect(response.request().postDataJSON()).toEqual({ enabled: value });
    expect(await response.json()).toMatchObject({
      code: 0,
      data: { exists: true, enabled: value },
    });
    await expect(enabled).toBeChecked({ checked: value });
    expect(await assistantState(page)).toMatchObject({
      exists: true,
      state: value ? 'ready' : 'off',
    });
  }
});

test('cancel assistant cleanup before explicitly resetting the sleeping workspace once', async ({
  page,
  request,
}) => {
  const panel = await openSandbox(page);
  const empty = panel.getByRole('button', { name: 'Empty the sandbox' });
  await empty.click();
  const modal = page.getByRole('alertdialog');
  await modal.getByRole('button', { name: 'Cancel' }).click();
  await expect(modal).toHaveCount(0);
  expect(await assistantState(page)).toMatchObject({ exists: true });
  // The confirmation dialog takes focus away from the popover. Reopen
  // from a fresh page so both assertions exercise persisted storage.
  await openSandbox(page, true);
  await expect(panel.getByRole('status')).toHaveText('Asleep');
  await empty.click();
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(assistant + '/reset')),
    modal.getByRole('button', { name: 'Confirm', exact: true }).click(),
  ]);
  expect(await response.json()).toMatchObject({
    code: 0,
    data: { exists: false, awake: false },
  });
  await expect(modal).toHaveCount(0);
  expect(await assistantState(page)).toMatchObject({ exists: false });
  await openSandbox(page, true);
  await expect(panel.getByRole('status')).toHaveText('Not used yet');
  await expect(empty).toHaveCount(0);
  expect(await api(request, 'GET', sessions)).toEqual([]);
  expect((await api(request, 'GET', workspace)).limits).toEqual({
    timeout_sec: 7,
  });
});
