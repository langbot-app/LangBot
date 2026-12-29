import { expect, test, type Page } from './observed';
import { api, openApp, pipelineId, restartCore } from './stack';

const source = process.env.LANGBOT_OLD_CHAT!;
const model = process.env.LANGBOT_OLD_CHAT_MODEL!;
const runner = process.env.LANGBOT_OLD_CHAT_RUNNER!;
const root = '/api/v1/pipelines';
const migration = root + '/_/migration';
const address = '/home/pipelines?id=' + source;

async function review(page: Page) {
  await openApp(page, address);
  await page
    .getByRole('button', { name: 'Review migration', exact: true })
    .click();
  return page.getByRole('dialog', { name: 'Chat migration' });
}

async function verifyMigrated(page: Page) {
  const read = async (id: string) =>
    (await api(page.request, 'GET', root + '/' + id)).pipeline;
  const stored = await read(source);
  expect(stored.name).toBe('Old parcel desk');
  expect(stored.description).toBe('Original instructions');
  const ai = stored.config.ai;
  expect(ai.runner).toEqual({ id: runner, 'expire-time': 0 });
  expect(ai).not.toHaveProperty('local-agent');
  expect(ai.runner_config[runner]).toMatchObject({
    model: { primary: model },
    prompt: [{ role: 'system', content: 'Answer for the parcel desk.' }],
    'enable-all-tools': false,
    tools: [],
  });
  expect((await read(pipelineId)).config.ai.runner.id).toBe(
    'plugin:e2e/agent-runner-qa/default',
  );
}

test('inspect and close an old Chat without migrating the runner or changing its metadata', async ({
  page,
}) => {
  const writes: string[] = [];
  page.on('request', (r) => {
    const p = new URL(r.url()).pathname;
    if (
      (p === migration + '/execute' || p === root + '/' + source) &&
      r.method() !== 'GET'
    )
      writes.push(r.method());
  });
  const modal = await review(page);
  await modal.getByRole('button', { name: 'View Chats' }).click();
  await expect(
    modal.getByText('Old parcel desk', { exact: true }),
  ).toBeVisible();
  await modal
    .getByRole('button', { name: 'Close', exact: true })
    .first()
    .click();
  await expect(modal).toHaveCount(0);
  await expect(
    page.getByText(/Legacy configuration is read-only until migration/),
  ).toBeVisible();
  const { pipeline } = await api(page.request, 'GET', root + '/' + source);
  expect(pipeline.description).toBe('Original instructions');
  expect(pipeline.config.ai.runner.runner).toBe('local-agent');
  expect(writes).toEqual([]);
});

test('migrate only the legacy Chat and keep the neighboring Runner configuration untouched', async ({
  page,
}) => {
  const modal = await review(page);
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' &&
        r.url().endsWith(migration + '/execute'),
    ),
    modal
      .getByRole('button', { name: 'Migrate data only', exact: true })
      .click(),
  ]);
  expect(response.request().postDataJSON()).toEqual({
    confirmed: true,
    all: true,
    install_plugins: false,
  });
  const result = await response.json();
  expect(result.code).toBe(0);
  expect(result.data.pipeline_uuids).toEqual([source]);
  await expect(modal).toContainText('1 migrated; 0 need attention.', {
    timeout: 30_000,
  });
  const task = await api(
    page.request,
    'GET',
    '/api/v1/system/tasks/' + result.data.task_id,
  );
  expect(task.task_context.metadata.results).toMatchObject([
    { pipeline_uuid: source, state: 'migrated', code: 'data_only' },
  ]);
  await verifyMigrated(page);
  await Promise.all([
    page.waitForEvent('load'),
    modal.getByRole('button', { name: 'Done', exact: true }).click(),
  ]);
  await expect(
    page.getByPlaceholder('Send Private Chat message...'),
  ).toBeVisible();
});

test('a migrated Chat uses the preserved model and system instructions after restarting Core', async ({
  page,
}) => {
  await restartCore();
  const [preview] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(migration + '/preview')),
    openApp(page, address),
  ]);
  const rows: { pipeline_uuid: string; state: string }[] = (
    await preview.json()
  ).data.items;
  expect(rows.find((item) => item.pipeline_uuid === source)?.state).toBe(
    'already_current',
  );
  await expect(
    page.getByRole('button', { name: 'Review migration', exact: true }),
  ).toHaveCount(0);
  await verifyMigrated(page);
  const input = page.getByPlaceholder('Send Private Chat message...');
  await expect(input).toBeEnabled({ timeout: 25_000 });
  await input.fill('Open the parcel desk');
  await input.press('Enter');
  await expect(page.getByText('Dock 42 is open.', { exact: true })).toBeVisible(
    { timeout: 25_000 },
  );
});
