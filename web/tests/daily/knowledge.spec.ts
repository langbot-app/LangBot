import {
  test,
  expect,
  type APIRequestContext,
  type Locator,
  type Page,
} from '@playwright/test';
import { api, openApp, restartCore } from './stack';

test.use({ actionTimeout: 10_000 });
const bases = '/api/v1/knowledge/bases';
const engine = 'langbot-team/LangRAG';
const archive = process.env.LANGBOT_KNOWLEDGE_ARCHIVE!;

async function library(request: APIRequestContext, name: string) {
  const { uuid } = await api(request, 'POST', bases, {
    name,
    knowledge_engine_plugin_id: engine,
  });
  return uuid as string;
}

async function publish(
  request: APIRequestContext,
  id: string,
  name: string,
  markdown: string,
) {
  const { file_id } = await api(request, 'POST', `${bases}/${id}/documents`, {
    name,
    markdown,
  });
  return `${bases}/${id}/files/${file_id}`;
}

async function retrieve(request: APIRequestContext, id: string, query: string) {
  const { results } = await api(request, 'POST', `${bases}/${id}/retrieve`, {
    query,
  });
  return results;
}

async function search(page: Page, query: string, expected: string) {
  await page.getByRole('button', { name: 'Retrieve Test' }).click();
  await page.getByPlaceholder('Enter query text...').fill(query);
  await page.getByRole('button', { name: 'Query', exact: true }).click();
  await expect(
    page.locator('[data-slot="card-content"]').filter({ hasText: expected }),
  ).toBeVisible();
}

async function submitUpload(
  page: Page,
  id: string,
  files: Parameters<Locator['setInputFiles']>[0],
) {
  await openApp(page, `/home/knowledge?id=${id}`);
  await page.getByRole('button', { name: 'Upload', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Upload', exact: true });
  await dialog.locator('#file-upload').setInputFiles(files);
  await dialog.getByRole('button', { name: /^Upload(?: \(\d+\))?$/ }).click();
  return dialog;
}

// One ZIP submission returns only the first task ID. Wait for every member
// and check the whole list so hidden entries and duplicate imports fail too.
async function expectIndexed(
  request: APIRequestContext,
  id: string,
  names: string[],
) {
  await expect
    .poll(
      async () => {
        const { files } = await api(request, 'GET', `${bases}/${id}/files`);
        return files
          .map((f: { file_name: string; status: string }) => [
            f.file_name,
            f.status,
          ])
          .sort();
      },
      { timeout: 30_000 },
    )
    .toEqual([...names].sort().map((name) => [name, 'completed']));
}

async function option(page: Page, name: string) {
  await page
    .locator('[data-knowledge-reader] header')
    .getByRole('button', { name, exact: true })
    .click();
}

const save = (page: Page) =>
  page.getByRole('button', { name: 'Save', exact: true }).click();
// The editor renders unsaved Markdown too. Await the write response before
// asserting on either a second client or a newly loaded view.
async function commit(
  page: Page,
  action: () => Promise<void>,
  allowConflict = false,
) {
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) => {
        const path = new URL(r.url()).pathname;
        if (!path.startsWith(bases + '/')) return false;
        switch (r.request().method()) {
          case 'PUT':
            return path.endsWith('/document');
          case 'POST':
            return path.endsWith('/documents') || path.endsWith('/restore');
          case 'DELETE':
            return path.includes('/files/');
          default:
            return false;
        }
      },
      { timeout: 20_000 },
    ),
    action(),
  ]);
  const body = await response.json();
  if (allowConflict && response.status() === 409) {
    expect(body.code).toBe('knowledge_document_conflict');
    return 'conflict';
  }
  expect(response.status()).toBe(200);
  expect(body.code).toBe(0);
  return 'saved';
}

const content = (page: Page) =>
  page.getByRole('textbox', { name: 'Document content' });

async function revise(page: Page, before: string, after: string) {
  await expect(page.locator('article')).toContainText(before);
  await option(page, 'Markdown source');
  await expect(content(page)).toHaveValue(before);
  await content(page).fill(after);
}

test('Test a local provider and persist its new chat model', async ({
  page,
  request,
}) => {
  await openApp(page, '/home/bots?action=showModelSettings');
  const card = page
    .locator('[data-slot="card"]')
    .filter({ hasText: 'Browser support desk' });
  await card.getByRole('button', { name: 'Add', exact: true }).click();
  const editor = page.locator('[data-slot="popover-content"]');
  await editor.getByPlaceholder('Model Name').fill('browser-model');
  await editor.getByRole('button', { name: 'Test', exact: true }).click();
  await expect(editor.getByRole('button', { name: /^\d+\.\d+s$/ })).toBeVisible(
    { timeout: 15_000 },
  );
  await editor.getByRole('button', { name: 'Add', exact: true }).click();
  await expect(editor).toHaveCount(0);
  const { models } = await api(request, 'GET', '/api/v1/provider/models/llm');
  expect(
    models.filter((x: { name: string }) => x.name === 'browser-model'),
  ).toEqual([
    expect.objectContaining({
      provider_uuid: process.env.LANGBOT_KNOWLEDGE_PROVIDER,
    }),
  ]);
  await page.reload();
  await card.getByRole('button', { name: 'Expand', exact: true }).click();
  await expect(card.getByText('browser-model', { exact: true })).toBeVisible();
});

test('Require an embedding selection before creating and searching a hybrid library', async ({
  page,
  request,
}) => {
  await openApp(page, '/home/knowledge?id=new');
  const name = 'Hybrid service notes';
  await page.locator('input[name="name"]').fill(name);
  await page.getByRole('switch', { name: 'Enable vector search' }).click();
  await save(page);
  await expect(
    page.getByText('Embedding model is required for this engine'),
  ).toBeVisible();
  const matches = async () =>
    (await api(request, 'GET', bases)).bases.filter(
      (b: { name: string }) => b.name === name,
    );
  expect(await matches()).toHaveLength(0);
  await page
    .locator('[data-guide="knowledge-vector-model"]')
    .getByRole('combobox')
    .click();
  await page.getByRole('option', { name: /mock-embedding/ }).click();
  await save(page);
  const settings = page.getByRole('button', {
    name: 'Knowledge base settings',
  });
  await expect(settings).toBeVisible({ timeout: 15_000 });
  const list = await matches();
  expect(list).toHaveLength(1);
  const id = list[0].uuid;
  const { base } = await api(request, 'GET', `${bases}/${id}`);
  expect(base).toMatchObject({
    initialized: true,
    retrieval_mode: 'hybrid',
    creation_settings: {
      embedding_model_uuid: process.env.LANGBOT_KNOWLEDGE_EMBEDDING,
    },
  });
  await publish(request, id, 'Warranty.md', 'Aurora warranty covers HINGE412.');
  await page.reload();
  await search(page, 'Aurora warranty', 'HINGE412');
});

test('Import a ZIP and find only its visible documents after reload', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Archive import');
  const dialog = await submitUpload(page, id, archive);
  await expect(dialog).toHaveCount(0);
  await expectIndexed(request, id, ['Pickup.md', 'Returns.md']);
  await page.reload();
  await page.getByRole('button', { name: 'Pickup.md', exact: true }).click();
  await expect(page.locator('article')).toContainText('LOCKER942');
  await search(page, 'Nimbus returns', 'BAY328');
  expect(await retrieve(request, id, 'RETIRED716')).toEqual([]);
});

test('Upload a Word document and replace its indexed text in the editor', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Counter locations');
  const dialog = await submitUpload(
    page,
    id,
    process.env.LANGBOT_KNOWLEDGE_WORD!,
  );
  await expect(dialog).toHaveCount(0);
  await expectIndexed(request, id, ['Counter.docx']);
  expect(await retrieve(request, id, 'COUNTER372')).toHaveLength(1);
  await revise(page, 'COUNTER372', 'Service moved to DESK493.');
  await commit(page, () => save(page));
  await page.reload();
  await expect(page.locator('article')).toContainText('DESK493');
  await search(page, 'Service moved', 'DESK493');
  expect(await retrieve(request, id, 'COUNTER372')).toEqual([]);
});

test('Repair a mixed upload without resubmitting the successful document', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Partial batch');
  const dialog = await submitUpload(page, id, [
    {
      name: 'Invoice.md',
      mimeType: 'text/markdown',
      buffer: Buffer.from('BILL932'),
    },
    {
      name: 'Dispatch.zip',
      mimeType: 'application/zip',
      buffer: Buffer.from('truncated'),
    },
  ]);
  await expect(dialog.getByRole('alert')).toContainText(
    'Cannot read this ZIP file',
  );
  await expectIndexed(request, id, ['Invoice.md']);
  await dialog.getByRole('button', { name: 'Remove Dispatch.zip' }).click();
  await dialog.locator('#file-upload').setInputFiles(archive);
  await dialog.getByRole('button', { name: 'Upload (1)' }).click();
  await expect(dialog).toHaveCount(0);
  await expectIndexed(request, id, ['Invoice.md', 'Pickup.md', 'Returns.md']);
  expect(await retrieve(request, id, 'BILL932')).toHaveLength(1);
  expect(await retrieve(request, id, 'LOCKER942')).toHaveLength(1);
});

test('Publish Markdown from the editor and restore the first indexed version', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Returns revision log');
  await openApp(page, `/home/knowledge?id=${id}`);
  await page.getByRole('button', { name: 'New document' }).click();
  const title = page.getByRole('textbox', { name: 'Document title' });
  await title.fill('Returns');
  await title.press('Enter');
  await content(page).fill('ROUTE284');
  await commit(page, () => save(page));
  await expect(page.locator('article')).toContainText('ROUTE284');
  const { files } = await api(request, 'GET', `${bases}/${id}/files`);
  expect(files).toHaveLength(1);
  const file = `${bases}/${id}/files/${files[0].uuid}`;
  await revise(page, 'ROUTE284', 'ROUTE317');
  await commit(page, () => save(page));
  await expect(page.locator('article')).toContainText('ROUTE317');
  expect(JSON.stringify(await retrieve(request, id, 'ROUTE317'))).toContain(
    'ROUTE317',
  );
  await option(page, 'Version history');
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /Version 1/ })
    .click();
  await commit(page, () =>
    page.getByRole('button', { name: 'Restore this version' }).click(),
  );
  await expect(page.locator('article')).toContainText('ROUTE284');
  expect(await api(request, 'GET', file + '/document')).toMatchObject({
    version: 3,
    markdown: 'ROUTE284',
  });
  expect(await api(request, 'GET', file + '/versions/2')).toMatchObject({
    markdown: 'ROUTE317',
  });
  expect(await retrieve(request, id, 'ROUTE317')).toEqual([]);
  expect(JSON.stringify(await retrieve(request, id, 'ROUTE284'))).toContain(
    'ROUTE284',
  );
});

test('Protect the winning edit while keeping the stale tab draft recoverable', async ({
  page,
  context,
  request,
}) => {
  const id = await library(request, 'Concurrent editors');
  const file = await publish(request, id, 'Hours.md', 'SHIFT411');
  const peer = await context.newPage();
  const path = `/home/knowledge?id=${id}`;
  await Promise.all([openApp(page, path), openApp(peer, path)]);
  await Promise.all([
    revise(page, 'SHIFT411', 'SHIFT508'),
    revise(peer, 'SHIFT411', 'SHIFT609'),
  ]);
  await commit(page, () => save(page));
  await expect(page.locator('article')).toContainText('SHIFT508');
  expect(await commit(peer, () => save(peer), true)).toBe('conflict');
  await expect(peer.getByText(/A newer version was saved/)).toBeVisible();
  await expect(content(peer)).toHaveValue('SHIFT609');
  expect(await api(request, 'GET', file + '/document')).toMatchObject({
    version: 2,
    markdown: 'SHIFT508',
  });
  expect(await retrieve(request, id, 'SHIFT609')).toEqual([]);
  await peer.getByRole('button', { name: 'Cancel', exact: true }).click();
  await revise(peer, 'SHIFT508', 'SHIFT620');
  await commit(peer, () => save(peer));
  await expect(peer.locator('article')).toContainText('SHIFT620');
  expect(await api(request, 'GET', file + '/document')).toMatchObject({
    version: 3,
    markdown: 'SHIFT620',
  });
  await page.reload();
  await expect(page.locator('article')).toContainText('SHIFT620');
});

test('Keep only the winning search result when two editors save together', async ({
  page,
  context,
  request,
}) => {
  const id = await library(request, 'Racing editors');
  const file = await publish(request, id, 'Warehouse.md', 'WAREHOUSE01');
  const peer = await context.newPage();
  const path = `/home/knowledge?id=${id}`;
  const drafts = ['WAREHOUSE02', 'WAREHOUSE03'];
  const tabs = [page, peer];
  await Promise.all(
    tabs.map(async (tab, i) => {
      await openApp(tab, path);
      await revise(tab, 'WAREHOUSE01', drafts[i]);
    }),
  );
  const results = await Promise.all(
    tabs.map((tab) => commit(tab, () => save(tab), true)),
  );
  expect([...results].sort()).toEqual(['conflict', 'saved']);
  const winner = results.indexOf('saved'),
    loser = results.indexOf('conflict');
  await expect(
    tabs[loser].getByText(/A newer version was saved/),
  ).toBeVisible();
  await expect(content(tabs[loser])).toHaveValue(drafts[loser]);
  expect(await api(request, 'GET', file + '/document')).toMatchObject({
    version: 2,
    markdown: drafts[winner],
  });
  expect(await retrieve(request, id, drafts[loser])).toEqual([]);
  expect(JSON.stringify(await retrieve(request, id, drafts[winner]))).toContain(
    drafts[winner],
  );
});

test('Cancel then confirm deletion without removing the other indexed document', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Document retirement');
  await publish(request, id, 'Old.md', 'SILO569');
  await publish(request, id, 'Current.md', 'BAY724');
  await openApp(page, `/home/knowledge?id=${id}`);
  async function remove(action: string) {
    await page.getByRole('button', { name: 'Actions for Old.md' }).click();
    await page.getByRole('menuitem', { name: 'Delete', exact: true }).click();
    await page
      .getByRole('dialog')
      .getByRole('button', { name: action, exact: true })
      .click();
  }
  await remove('Cancel');
  expect(JSON.stringify(await retrieve(request, id, 'SILO569'))).toContain(
    'SILO569',
  );
  // The list is updated optimistically. Let its follow-up read finish
  // before navigating away and cancelling the server's DB transaction.
  const refreshed = page.waitForResponse(
    (r) =>
      r.request().method() === 'GET' &&
      new URL(r.url()).pathname === `${bases}/${id}/files`,
  );
  await commit(page, () => remove('Confirm Delete'));
  expect((await (await refreshed).json()).code).toBe(0);
  await expect(
    page.getByRole('button', { name: 'Old.md', exact: true }),
  ).toHaveCount(0);
  await page.reload();
  await expect(
    page.getByRole('button', { name: 'Current.md', exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Old.md', exact: true }),
  ).toHaveCount(0);
  expect(await retrieve(request, id, 'SILO569')).toEqual([]);
  expect(JSON.stringify(await retrieve(request, id, 'BAY724'))).toContain(
    'BAY724',
  );
});

test('Answer a fresh pipeline chat using only the revised return policy', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Headset support');
  const old = 'Frostglass headset exchanges use DEPOT214';
  const current = 'Frostglass headset exchanges use DEPOT806';
  await publish(request, id, 'Headsets.md', old);
  await publish(request, id, 'Speakers.md', 'Speakers use DEPOT729');
  await openApp(page, `/home/knowledge?id=${id}`);
  await page.getByRole('button', { name: 'Headsets.md', exact: true }).click();
  await revise(page, old, current);
  await commit(page, () => save(page));
  await expect(page.locator('article')).toContainText(current);
  const { uuid } = await api(request, 'POST', '/api/v1/pipelines', {
    name: 'Service desk',
    description: '',
  });
  const path = `/api/v1/pipelines/${uuid}`;
  const { pipeline } = await api(request, 'GET', path);
  const runner = process.env.LANGBOT_KNOWLEDGE_RUNNER!;
  pipeline.config.ai.runner = { id: runner, 'expire-time': 0 };
  pipeline.config.ai.runner_config = {
    [runner]: {
      model: { primary: process.env.LANGBOT_KNOWLEDGE_MODEL },
      'knowledge-bases': [id],
      'knowledge-tool-enabled': false,
      'retrieval-top-k': 1,
      'box-enabled': false,
      'enable-all-tools': false,
      tools: [],
    },
  };
  await api(request, 'PUT', path, { config: pipeline.config });
  await page.goto(`/home/pipelines?id=${uuid}`);
  const composer = page.getByPlaceholder('Send Private Chat message...');
  await composer.fill('Where should I return Frostglass headset exchanges?');
  await composer.press('Enter');
  await expect(
    page.getByText('Return the Frostglass headset to depot 806.', {
      exact: true,
    }),
  ).toBeVisible({ timeout: 25_000 });
});

test('Recover a saved document after Core restart and continue editing', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Restart handbook');
  const file = await publish(request, id, 'Depot.md', 'SHED230');
  await openApp(page, `/home/knowledge?id=${id}`);
  await revise(page, 'SHED230', 'SHED341');
  await commit(page, () => save(page));
  await expect(page.locator('article')).toContainText('SHED341');
  // Close the live event stream before a graceful stop. Reopen the same
  // bookmarked document with the original browser session after restart.
  const url = page.url();
  await page.goto('about:blank');
  await restartCore();
  await page.goto(url);
  await revise(page, 'SHED341', 'SHED452');
  await commit(page, () => save(page));
  await expect(page.locator('article')).toContainText('SHED452');
  expect(await api(request, 'GET', file + '/document')).toMatchObject({
    version: 3,
    markdown: 'SHED452',
  });
  expect(await retrieve(request, id, 'SHED341')).toEqual([]);
  expect(JSON.stringify(await retrieve(request, id, 'SHED452'))).toContain(
    'SHED452',
  );
});
