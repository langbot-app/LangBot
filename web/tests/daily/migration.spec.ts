import { test, expect, type Page } from './observed';
import { api, restartCore } from './stack';
import {
  migration,
  bases,
  backup,
  current,
  dialog,
  ids,
  prompt,
  status,
  afterDecision,
} from './knowledge-migration';

async function verifyCopies(page: Page) {
  expect(await ids(page)).toEqual([current, ...backup].sort());
  for (const [i, uuid] of backup.entries()) {
    const { base } = await api(page.request, 'GET', bases + '/' + uuid);
    expect(base).toMatchObject({
      uuid,
      name: ['Dock records', 'Route notes 北区'][i],
      description: ['Service desk', 'Dispatch'][i],
      knowledge_engine_plugin_id: 'langbot-team/LangRAG',
      retrieval_settings: { top_k: [3, 9][i] },
    });
  }
}

test('closing a pending knowledge import leaves both archives available on reload', async ({
  page,
}) => {
  const modal = await prompt(page);
  await page.keyboard.press('Escape');
  await expect(modal).toHaveCount(0);
  expect(await ids(page)).toEqual([current]);
  expect(await status(page)).toEqual({
    needed: true,
    internal_kb_count: 2,
    external_kb_count: 0,
  });
  await page.reload();
  await expect(modal).toBeVisible();
});

test('migrate two local libraries without installing from the marketplace or replacing a current library', async ({
  page,
  context,
}) => {
  const old = await context.newPage();
  const stale = await prompt(old);
  const modal = await prompt(page);
  const [reply] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' &&
        r.url().endsWith(migration + '/execute'),
    ),
    modal.getByRole('button', { name: 'Migrate Data Only' }).click(),
  ]);
  expect(reply.request().postDataJSON()).toEqual({ install_plugin: false });
  expect((await reply.json()).data.task_id).toBeTruthy();
  await expect(modal).toHaveCount(0, { timeout: 30_000 });
  expect((await status(page)).needed).toBe(false);
  await verifyCopies(page);
  const [duplicate] = await Promise.all([
    old.waitForResponse((r) => r.url().endsWith(migration + '/execute')),
    stale.getByRole('button', { name: 'Migrate Data Only' }).click(),
  ]);
  expect(duplicate.status()).toBe(400);
  expect((await duplicate.json()).code).toBe(-1);
  const [refreshed] = await Promise.all([
    old.waitForResponse((r) => r.url().endsWith(migration + '/status')),
    old.reload(),
  ]);
  expect(await refreshed.json()).toMatchObject({
    code: 0,
    data: { needed: false },
  });
  await expect(dialog(old)).toHaveCount(0);
  await verifyCopies(old);
});

test('restart keeps imported collections and independent top-k settings without another migration prompt', async ({
  page,
}) => {
  await restartCore();
  await afterDecision(page, [current, ...backup]);
  await verifyCopies(page);
  await page.goto('/home/knowledge?id=' + backup[1]);
  await expect(
    page.getByText('Route notes 北区', { exact: true }).first(),
  ).toBeVisible();
});
