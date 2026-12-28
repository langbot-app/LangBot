import {
  expect,
  test,
  type APIRequestContext,
  type Page,
} from '@playwright/test';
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

test('a desktop launch opens the dashboard without a second sign-in', async ({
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
  await expect(page).toHaveURL('/home');
  await expect(page.getByText('Execution Success Rate').first()).toBeVisible();
  await page.reload();
  await expect(page.getByRole('button', { name: 'Dashboard' })).toBeVisible();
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

test('local account opens the dashboard and survives a fresh navigation', async ({
  page,
}) => {
  await page.addInitScript(() =>
    localStorage.setItem('langbot_language', 'en-US'),
  );
  await page.goto('/login');
  await page.getByPlaceholder('Enter email address').fill('admin@langbot.test');
  await page.getByPlaceholder('Enter password').fill('admin');
  // The dashboard labels are visible before the corresponding data loads.
  const dashboard = ['data', 'executions', 'feedback', 'feedback/stats'].map(
    (path) =>
      page.waitForResponse(
        (response) =>
          new URL(response.url()).pathname === '/api/v1/monitoring/' + path,
      ),
  );
  await page.getByRole('button', { name: 'Login with password' }).click();
  await page
    .getByRole('dialog', { name: 'Review activity' })
    .getByRole('button', { name: 'Skip' })
    .click();
  await expect(page.getByRole('button', { name: 'Dashboard' })).toBeVisible();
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
