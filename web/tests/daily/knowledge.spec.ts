import {
  test,
  expect,
  type APIRequestContext,
  type Locator,
  type Page,
} from './observed';
import { api, openApp, restartCore } from './stack';

test.use({ actionTimeout: 10_000 });
const bases = '/api/v1/knowledge/bases';
const engine = 'langbot-team/LangRAG';
const archive = process.env.LANGBOT_KNOWLEDGE_ARCHIVE!;

async function library(
  request: APIRequestContext,
  name: string,
  hybrid = false,
) {
  const { uuid } = await api(request, 'POST', bases, {
    name,
    knowledge_engine_plugin_id: engine,
    ...(hybrid && {
      creation_settings: {
        embedding_model_uuid: process.env.LANGBOT_KNOWLEDGE_EMBEDDING,
      },
    }),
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

const providers = '/api/v1/provider/providers';
const chats = '/api/v1/provider/models/llm';
const localUrl = process.env.LANGBOT_MANAGED_PROVIDER_URL!;
const providerCard = (page: Page, name: string) =>
  page.locator('[data-slot="card"]').filter({ hasText: name });

async function submitChange(button: Locator, method: string, path: string) {
  const response = button.page().waitForResponse((r) => {
    const url = new URL(r.url());
    return (
      r.request().method() === method && url.pathname + url.search === path
    );
  });
  await button.click();
  const result = await response;
  expect(result.status()).toBe(200);
  const body = await result.json();
  expect(body.code).toBe(0);
  return body.data;
}

async function createChat(page: Page, name: string, modelName: string) {
  expect(new URL(localUrl).hostname).toBe('127.0.0.1');
  await openApp(page, '/home/bots?action=showModelSettings');
  await page.getByRole('button', { name: 'Add Provider', exact: true }).click();
  const form = page.getByRole('dialog', { name: 'Add Provider', exact: true });
  await form.locator('input[name="name"]').fill(name);
  await form.getByRole('button', { name: 'Select Provider Type' }).click();
  await page
    .getByPlaceholder('Search providers...')
    .fill('openai-chat-completions');
  await page
    .locator('[data-slot="popover-content"]')
    .getByText('OpenAI', { exact: true })
    .click();
  await form.locator('input[name="base_url"]').fill(localUrl);
  await form.locator('input[name="api_key"]').fill('fixture');
  const { uuid: provider } = await submitChange(
    form.getByRole('button', { name: 'Save', exact: true }),
    'POST',
    providers,
  );
  const card = providerCard(page, name);
  await card.getByRole('button', { name: 'Add', exact: true }).click();
  const editor = page.locator('[data-slot="popover-content"]');
  await editor.getByPlaceholder('Model Name').fill(modelName);
  const { uuid: model } = await submitChange(
    editor.getByRole('button', { name: 'Add', exact: true }),
    'POST',
    chats,
  );
  await expect(editor).toHaveCount(0);
  const saved = await api(page.request, 'GET', providers + '/' + provider);
  expect(saved.provider).toMatchObject({
    name,
    requester: 'openai-chat-completions',
    base_url: localUrl,
    llm_count: 1,
  });
  return { provider, model, card, editor };
}

async function editProvider(page: Page, card: Locator) {
  await card.locator('button:has(svg.lucide-settings)').click();
  return page.getByRole('dialog', { name: 'Edit Provider', exact: true });
}

async function verifyRemoval(page: Page, provider: string) {
  await page.reload();
  await expect(providerCard(page, 'Browser support desk')).toBeVisible();
  const current = await api(page.request, 'GET', providers);
  expect(current.providers).not.toContainEqual(
    expect.objectContaining({ uuid: provider }),
  );
  const { models } = await api(page.request, 'GET', chats);
  expect(models).not.toContainEqual(
    expect.objectContaining({ provider_uuid: provider }),
  );
  expect(models).toContainEqual(
    expect.objectContaining({
      uuid: process.env.LANGBOT_KNOWLEDGE_MODEL,
      provider_uuid: process.env.LANGBOT_KNOWLEDGE_PROVIDER,
      name: 'browser-support',
    }),
  );
}

test('Create and rename a local provider then delete its chat model and empty card', async ({
  page,
}) => {
  const name = 'Dispatch desk';
  const { provider, model, card } = await createChat(page, name, 'desk-chat');
  const form = await editProvider(page, card);
  const renamed = 'Service counter';
  await form.locator('input[name="name"]').fill(renamed);
  await submitChange(
    form.getByRole('button', { name: 'Save', exact: true }),
    'PUT',
    providers + '/' + provider,
  );
  await page.reload();
  const updated = providerCard(page, renamed);
  await updated.getByRole('button', { name: 'Expand', exact: true }).click();
  await expect(updated.getByText('desk-chat', { exact: true })).toBeVisible();
  const remove = updated.locator('button:has(svg.lucide-trash-2)');
  const confirm = page
    .locator('[data-slot="popover-content"]')
    .getByRole('button', { name: 'Delete', exact: true });
  await remove.click();
  await submitChange(confirm, 'DELETE', chats + '/' + model);
  await expect(updated.getByText('desk-chat', { exact: true })).toHaveCount(0);
  const empty = await api(page.request, 'GET', providers + '/' + provider);
  expect(empty.provider).toMatchObject({ name: renamed, llm_count: 0 });
  // The card's trash action replaces the model's once the provider is empty.
  await remove.click();
  await submitChange(confirm, 'DELETE', providers + '/' + provider);
  await expect(updated).toHaveCount(0);
  await verifyRemoval(page, provider);
});

test('Retest an edited chat model and cancel then confirm provider cascade deletion', async ({
  page,
}) => {
  const { provider, model, card, editor } = await createChat(
    page,
    'Revised service',
    'browser-draft',
  );
  const expand = card.getByRole('button', { name: 'Expand', exact: true });
  await expand.click();
  await card.getByText('browser-draft', { exact: true }).click();
  await editor.getByPlaceholder('Model Name').fill('browser-revised');
  await editor.getByRole('spinbutton').fill('16384');
  const path = chats + '/' + model;
  await submitChange(
    editor.getByRole('button', { name: 'Save', exact: true }),
    'PUT',
    path,
  );
  await page.reload();
  await expand.click();
  await card.getByText('browser-revised', { exact: true }).click();
  await expect(editor.getByRole('spinbutton')).toHaveValue('16384');
  await editor.getByRole('button', { name: 'Test', exact: true }).click();
  await expect(editor.getByRole('button', { name: /^\d+\.\d+s$/ })).toBeVisible(
    { timeout: 15_000 },
  );
  await page.keyboard.press('Escape');
  const form = await editProvider(page, card);
  const remove = form.getByRole('button', { name: 'Delete', exact: true });
  const confirm = page.getByRole('alertdialog');
  await remove.click();
  await confirm.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(confirm).toHaveCount(0);
  expect((await api(page.request, 'GET', path)).model).toMatchObject({
    name: 'browser-revised',
    provider_uuid: provider,
    context_length: 16384,
  });
  await remove.click();
  await submitChange(
    confirm.getByRole('button', { name: 'Delete', exact: true }),
    'DELETE',
    providers + '/' + provider + '?cascade=true',
  );
  await expect(card).toHaveCount(0);
  await verifyRemoval(page, provider);
});

test('Require an embedding selection before creating and searching a hybrid library', async ({
  page,
  request,
}) => {
  await openApp(page, '/home/knowledge?id=new');
  const name = 'Hybrid service notes';
  await page.locator('input[name="name"]').fill(name);
  const form = page.locator('#kb-form');
  const next = form.getByRole('button', { name: 'Next' });
  await next.click();
  await next.click();
  await form.getByRole('button', { name: 'Indexing', exact: true }).click();
  await form.getByRole('switch', { name: 'Enable vector search' }).click();
  await form.getByRole('button', { name: 'Create', exact: true }).click();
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
  await form.getByRole('button', { name: 'Create', exact: true }).click();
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

test('Read the retained text upload separately from its saved revision', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Retained originals');
  await api(request, 'PUT', `${bases}/${id}`, { retain_originals: true });
  const original = 'Dispatch desk: HARBOR612';
  const revised = 'Dispatch desk: MARINA835';
  const dialog = await submitUpload(page, id, {
    name: 'Dispatch.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from(original),
  });
  await expect(dialog).toHaveCount(0);
  await expectIndexed(request, id, ['Dispatch.txt']);
  // The retained file opens in the original reader. Check the published
  // passages independently, using the same file ID across both revisions.
  const { files } = await api(request, 'GET', `${bases}/${id}/files`);
  const chunks = `${bases}/${id}/files/${files[0].uuid}/chunks`;
  async function expectPassage(document: string) {
    expect(await api(request, 'GET', chunks)).toMatchObject({
      total: 1,
      items: [{ document }],
    });
  }
  await expectPassage(original);
  const preview = page.locator('article pre');
  const parsed = page.locator('article .markdown-body');
  await expect(preview).toHaveText(original, { timeout: 15_000 });
  await option(page, 'Parsed text');
  await expect(parsed).toHaveText(original);
  await revise(page, original, revised);
  await commit(page, () => save(page));
  await page.reload();
  await expect(parsed).toHaveText(revised);
  await option(page, 'Original file');
  await expect(preview).toHaveText(original);
  await option(page, 'Parsed text');
  await expect(parsed).toHaveText(revised);
  await expectPassage(revised);
  expect(await retrieve(request, id, 'HARBOR612')).toEqual([]);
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

async function openSettings(page: Page, id: string) {
  await openApp(page, `/home/knowledge?id=${id}`);
  await page.getByRole('button', { name: 'Knowledge base settings' }).click();
  return page.getByRole('dialog', { name: 'Knowledge base settings' });
}

async function changeIndex(page: Page, id: string, enabled: boolean) {
  const dialog = await openSettings(page, id);
  const toggle = dialog.getByRole('switch', { name: 'Enable vector search' });
  await expect(toggle).toBeChecked({ checked: !enabled });
  await toggle.click();
  if (enabled) {
    await dialog
      .locator('[data-guide="knowledge-vector-model"]')
      .getByRole('combobox')
      .click();
    await page.getByRole('option', { name: /mock-embedding/ }).click();
  } else {
    await expect(
      dialog.getByText(/Saving removes the vector index/),
    ).toBeVisible();
  }
  const path = `${bases}/${id}/vector-index`;
  await submitChange(
    dialog.getByRole('button', { name: 'Save', exact: true }),
    'PUT',
    path,
  );
  // Admission of the background job is not publication of the index.
  await expect
    .poll(() => api(page.request, 'GET', path), { timeout: 30_000 })
    .toMatchObject({
      status: 'idle',
      enabled,
      embedding_model_uuid: enabled
        ? process.env.LANGBOT_KNOWLEDGE_EMBEDDING
        : null,
      ...(enabled && { processed: 2, total: 2 }),
    });
  await expect(toggle).toBeEnabled({ timeout: 15_000 });
  await expect(toggle).toBeChecked({ checked: enabled });
  await dialog.getByRole('button', { name: 'Close' }).click();
  await expect(dialog).toBeHidden();
  await page.reload();
  const { base } = await api(page.request, 'GET', `${bases}/${id}`);
  expect(base.retrieval_mode).toBe(enabled ? 'hybrid' : 'full_text');
}

test('Build a vector index from the current versions of existing documents', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Ferry crossings');
  const file = await publish(
    request,
    id,
    'North.md',
    'Northern ferry HATCH061',
  );
  await publish(request, id, 'South.md', 'Southern ferry ARCH519');
  await api(request, 'PUT', file + '/document', {
    expected_version: 1,
    markdown: 'Northern ferry HATCH082',
  });
  await changeIndex(page, id, true);
  // The fixture separately inspects the passages submitted for embedding.
  await search(page, 'Northern ferry', 'HATCH082');
  await expect(page.getByText(/HATCH061/)).toHaveCount(0);
});

test('Remove a vector index without losing full-text search or document history', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Warehouse access', true);
  const file = await publish(request, id, 'Entry.md', 'DOOR183');
  await api(request, 'PUT', file + '/document', {
    expected_version: 1,
    markdown: 'DOOR740',
  });
  await changeIndex(page, id, false);
  await search(page, 'DOOR740', 'DOOR740');
  expect(await retrieve(request, id, 'DOOR183')).toEqual([]);
  expect(await api(request, 'GET', file + '/versions/1')).toMatchObject({
    markdown: 'DOOR183',
  });
  expect(await api(request, 'GET', file + '/document')).toMatchObject({
    version: 2,
    markdown: 'DOOR740',
  });
});

test('Keep originals only for files uploaded after retention is enabled', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Archive policy');
  async function upload(name: string, text: string) {
    const dialog = await submitUpload(page, id, {
      name,
      mimeType: 'text/plain',
      buffer: Buffer.from(text),
    });
    await expect(dialog).toBeHidden();
  }
  await upload('Earlier.txt', 'SHELF104');
  await expectIndexed(request, id, ['Earlier.txt']);
  const dialog = await openSettings(page, id);
  const retention = dialog.getByRole('switch', {
    name: 'Keep original uploads',
  });
  await expect(retention).not.toBeChecked();
  await retention.click();
  await submitChange(
    dialog.getByRole('button', { name: 'Save', exact: true }),
    'PUT',
    `${bases}/${id}`,
  );
  await expect(
    dialog.getByRole('button', { name: 'Save', exact: true }),
  ).toBeDisabled();
  await dialog.getByRole('button', { name: 'Close' }).click();
  await upload('Later.txt', 'SHELF259');
  await expectIndexed(request, id, ['Earlier.txt', 'Later.txt']);
  await expect(page.locator('article pre')).toHaveText('SHELF259', {
    timeout: 15_000,
  });
  const { files } = await api(request, 'GET', `${bases}/${id}/files`);
  expect(files).toEqual(
    expect.arrayContaining([
      expect.objectContaining({ file_name: 'Earlier.txt', artifact_id: null }),
      expect.objectContaining({
        file_name: 'Later.txt',
        artifact_id: expect.stringMatching(/^art_/),
      }),
    ]),
  );
  await page.getByRole('button', { name: 'Earlier.txt', exact: true }).click();
  await expect(page.locator('article .markdown-body')).toHaveText('SHELF104');
  await expect(page.getByRole('button', { name: 'Original file' })).toHaveCount(
    0,
  );
});

const legacyId = process.env.LANGBOT_LEGACY_LIBRARY!;
const firstPage = Array.from({ length: 20 }, (_, i) => `Quay ${i + 1}`);

async function openLedger(page: Page) {
  await openApp(page, `/home/knowledge?id=${legacyId}`);
  await page.getByRole('button', { name: 'Ledger.md', exact: true }).click();
  const reader = page.locator('article');
  await expect(
    reader.getByText('The original file is unavailable.'),
  ).toBeVisible();
  await expect(reader.locator('section p')).toHaveText(firstPage);
  return reader;
}

test('Page through legacy passages without a retained original or an editable revision', async ({
  page,
  request,
}) => {
  const { files } = await api(request, 'GET', `${bases}/${legacyId}/files`);
  const ledger = files.find(
    (f: { file_name: string }) => f.file_name === 'Ledger.md',
  );
  expect(ledger).toMatchObject({ artifact_id: null, document_version: 0 });
  const reader = await openLedger(page);
  await expect(
    page.getByRole('button', { name: 'Markdown source' }),
  ).toHaveCount(0);
  const next = reader.getByRole('button', { name: 'Next', exact: true });
  const previous = reader.getByRole('button', {
    name: 'Previous',
    exact: true,
  });
  await expect(previous).toHaveCount(0);
  const [response] = await Promise.all([
    page.waitForResponse((r) => {
      const url = new URL(r.url());
      return (
        url.pathname === `${bases}/${legacyId}/files/${ledger.uuid}/chunks` &&
        url.searchParams.get('offset') === '20'
      );
    }),
    next.click(),
  ]);
  expect(response.status()).toBe(200);
  expect((await response.json()).data).toMatchObject({
    total: 21,
    items: [{ document: 'Quay 21' }],
  });
  await expect(reader.locator('section p')).toHaveText(['Quay 21']);
  await expect(
    reader.getByRole('heading', { name: 'Passage 21' }),
  ).toBeVisible();
  await expect(next).toHaveCount(0);
  await previous.click();
  await expect(reader.locator('section p')).toHaveText(firstPage);
  await expect(previous).toHaveCount(0);
});

test('Reset the passage offset and isolate legacy excerpts when switching files', async ({
  page,
}) => {
  const reader = await openLedger(page);
  const next = reader.getByRole('button', { name: 'Next', exact: true });
  await next.click();
  await expect(reader.locator('section p')).toHaveText(['Quay 21']);
  await page.getByRole('button', { name: 'Notice.md', exact: true }).click();
  await expect(reader.locator('section p')).toHaveText(['Berth 1']);
  await expect(
    reader.getByRole('heading', { name: 'Passage 1', exact: true }),
  ).toBeVisible();
  await expect(next).toHaveCount(0);
  await expect(reader.getByRole('button', { name: 'Previous' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Ledger.md', exact: true }).click();
  await expect(reader.locator('section p')).toHaveText(firstPage);
  await expect(next).toBeVisible();
});

test('Rename a document without changing the open reader or indexed content', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Travel guide');
  const target = await publish(request, id, 'Route.md', 'SHUTTLE503');
  await publish(request, id, 'Guide.md', 'Hotel [directions](Route.md)');
  await openApp(page, `/home/knowledge?id=${id}`);
  const rail = page.getByRole('navigation', { name: 'Documents' });
  await rail.getByRole('button', { name: 'Guide.md', exact: true }).click();
  const link = page
    .locator('article')
    .getByRole('button', { name: 'directions' });
  await expect(link).toBeVisible();
  const input = rail.getByRole('textbox', { name: 'File Name' });
  async function rename(name: string, key: string) {
    await rail.getByRole('button', { name: 'Actions for Route.md' }).click();
    await page.getByRole('menuitem', { name: 'Rename' }).click();
    await input.fill(name);
    await input.press(key);
    await expect(input).toBeHidden();
  }
  await rename('Discarded.md', 'Escape');
  await rename('Directions.md', 'Enter');
  await expect(link).toBeVisible();
  await page.reload();
  await expect(
    rail.getByRole('button', { name: 'Directions.md', exact: true }),
  ).toBeVisible();
  await rail.getByRole('button', { name: 'Guide.md', exact: true }).click();
  // A relative link authored before the rename still resolves by original name.
  await link.click();
  await expect(page.locator('article')).toContainText('SHUTTLE503');
  expect(await api(request, 'GET', target + '/document')).toMatchObject({
    version: 1,
    markdown: 'SHUTTLE503',
  });
  expect(await retrieve(request, id, 'SHUTTLE503')).toHaveLength(1);
});

test('Save a pasted image as an artifact and read its original bytes after reload', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Maps');
  const file = await publish(request, id, 'Site.md', 'Entrance');
  await openApp(page, `/home/knowledge?id=${id}`);
  await revise(page, 'Entrance', 'Entrance MAP184');
  const body = content(page);
  const png = await body.evaluate((element) => {
    const canvas = document.createElement('canvas');
    canvas.width = 17;
    canvas.height = 11;
    canvas.getContext('2d')!.fillRect(1, 1, 10, 4);
    const encoded = canvas.toDataURL().split(',')[1];
    const clipboardData = new DataTransfer();
    clipboardData.items.add(
      new File(
        [Uint8Array.from(atob(encoded), (c) => c.charCodeAt(0))],
        'north.png',
        { type: 'image/png' },
      ),
    );
    element.dispatchEvent(
      new ClipboardEvent('paste', {
        bubbles: true,
        cancelable: true,
        clipboardData,
      }),
    );
    return encoded;
  });
  await expect(body).toHaveValue(
    /^Entrance MAP184!\[north\]\(kb-image:art_[0-9a-f]{32}\)$/,
  );
  const markdown = await body.inputValue();
  await commit(page, () => save(page));
  const image = page.locator('article img[alt="north"]');
  await expect(image).toBeVisible();
  const path = `${bases}/${id}/images/${markdown.split('kb-image:')[1].slice(0, -1)}`;
  const [download] = await Promise.all([
    page.waitForResponse((r) => new URL(r.url()).pathname === path),
    page.reload(),
  ]);
  expect(await download.body()).toEqual(Buffer.from(png, 'base64'));
  await expect(image).toHaveJSProperty('naturalWidth', 17);
  expect(await api(request, 'GET', file + '/document')).toMatchObject({
    version: 2,
    markdown,
  });
});

test('Cancel library deletion then remove only the selected knowledge base', async ({
  page,
  request,
}) => {
  const id = await library(request, 'Former team');
  const neighbor = await library(request, 'Active team');
  await publish(request, id, 'Roster.md', 'CREW186');
  await publish(request, neighbor, 'Roster.md', 'CREW703');
  const dialog = await openSettings(page, id);
  const remove = dialog.getByRole('button', {
    name: 'Delete this knowledge base',
  });
  const confirm = page.getByRole('dialog', { name: 'Confirm Delete' });
  await remove.click();
  await confirm.getByRole('button', { name: 'Cancel' }).click();
  await expect(confirm).toBeHidden();
  expect(await retrieve(request, id, 'CREW186')).toHaveLength(1);
  await remove.click();
  await submitChange(
    confirm.getByRole('button', { name: 'Confirm Delete' }),
    'DELETE',
    `${bases}/${id}`,
  );
  await expect(confirm).toBeHidden();
  const list = (await api(request, 'GET', bases)).bases;
  expect(list).not.toContainEqual(expect.objectContaining({ uuid: id }));
  expect(list).toContainEqual(expect.objectContaining({ uuid: neighbor }));
  await page.goto(`/home/knowledge?id=${neighbor}`);
  await expect(page.locator('article')).toContainText('CREW703');
  expect(await retrieve(request, neighbor, 'CREW703')).toHaveLength(1);
});
