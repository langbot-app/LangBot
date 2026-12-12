import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

const engine = {
  plugin_id: 'langbot-team/LangRAG',
  name: { en_US: 'LangRAG' },
  capabilities: ['doc_ingestion', 'doc_parsing'],
  creation_schema: {
    schema: [
      {
        name: 'embedding_model_uuid',
        type: 'embedding-model-selector',
        label: { en_US: 'Embedding Model' },
        description: { en_US: 'Leave empty for full-text search.' },
        required: false,
        default: '',
      },
      {
        name: 'chunk_size',
        type: 'integer',
        label: { en_US: 'Chunk Size' },
        default: 512,
      },
    ],
  },
  retrieval_schema: {
    schema: [
      {
        name: 'search_type',
        type: 'select',
        label: { en_US: 'Search Type' },
        default: 'vector',
        options: ['vector', 'full_text', 'hybrid'].map((name) => ({
          name,
          label: { en_US: name },
        })),
      },
    ],
  },
};

test.beforeEach(async ({ page }) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.route('**/api/v1/knowledge/engines', (route) =>
    route.fulfill({ json: { code: 0, data: { engines: [engine] } } }),
  );
  await page.route('**/api/v1/provider/models/embedding', (route) =>
    route.fulfill({
      json: { code: 0, data: { models: [{ uuid: 'model-1', name: 'Tiny' }] } },
    }),
  );
});

async function save(page: Page, method: 'POST' | 'PUT') {
  const request = page.waitForRequest(
    (req) => req.method() === method && req.url().includes('/knowledge/bases'),
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  return (await request).postDataJSON();
}

test('LangRAG defaults to full text through draft initialization without loading embedding models', async ({
  page,
}) => {
  const modelRequests: string[] = [];
  page.on('request', (req) => {
    if (req.url().includes('/provider/models/embedding'))
      modelRequests.push(req.url());
  });
  await page.goto('/home/knowledge?id=new');
  await page.locator('input[name="name"]').fill('Handbook');
  const toggle = page.getByRole('switch', { name: 'Enable vector search' });
  await expect(toggle).toBeVisible();
  await expect(toggle).not.toBeChecked();
  await expect(page.getByText(/Full-text search \(no embedding/)).toHaveCount(
    0,
  );
  await expect(page.getByText('Advanced options')).toHaveCount(0);
  await expect(page.getByText('Embedding Model', { exact: true })).toHaveCount(
    0,
  );
  await expect(page.getByText('Knowledge engine is required')).toHaveCount(0);
  const expected = {
    creation_settings: { embedding_model_uuid: '', chunk_size: 512 },
    retrieval_settings: { search_type: 'full_text' },
  };
  expect(await save(page, 'POST')).toMatchObject({
    ...expected,
    defer_initialization: true,
  });
  await expect(page.getByText('Chunk Size')).toBeVisible();
  await expect(page.getByText('Search Type')).toHaveCount(0);
  expect(await save(page, 'PUT')).toMatchObject({
    ...expected,
    initialize_engine: true,
  });
  await expect(toggle).toHaveCount(0);
  expect(modelRequests).toEqual([]);
});

test('vector opt-in requires a model, defaults to hybrid and can be cleared before initialization', async ({
  page,
}) => {
  await page.goto('/home/knowledge?id=new');
  await page.locator('input[name="name"]').fill('Handbook');
  const toggle = page.getByRole('switch', { name: 'Enable vector search' });
  await toggle.click();
  await expect(page.getByText('Leave empty for full-text search.')).toHaveCount(
    0,
  );
  await expect(
    page
      .locator('[data-guide="knowledge-engine-parameters"]')
      .getByRole('combobox'),
  ).toBeVisible();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(
    page.getByText('Embedding model is required for this engine'),
  ).toBeVisible();
  await page
    .locator('[data-guide="knowledge-engine-parameters"]')
    .getByRole('combobox')
    .click();
  await page.getByRole('option', { name: /Tiny/ }).click();
  expect(await save(page, 'POST')).toMatchObject({
    creation_settings: { embedding_model_uuid: 'model-1' },
    retrieval_settings: { search_type: 'hybrid' },
  });
  await expect(page.getByText('Chunk Size')).toBeVisible();
  await expect(toggle).toBeChecked();
  await toggle.click();
  await expect(page.getByText('Embedding Model', { exact: true })).toHaveCount(
    0,
  );
  expect(await save(page, 'PUT')).toMatchObject({
    creation_settings: { embedding_model_uuid: '' },
    retrieval_settings: { search_type: 'full_text' },
  });
});

test('an initialized legacy base keeps its existing vector configuration', async ({
  page,
}) => {
  const base = {
    uuid: 'old',
    name: 'Legacy',
    initialized: true,
    retrieval_mode: 'legacy',
    knowledge_engine_plugin_id: engine.plugin_id,
    creation_settings: { embedding_model_uuid: 'model-1' },
    retrieval_settings: { search_type: 'vector' },
  };
  await page.route('**/api/v1/knowledge/bases/old', (route) =>
    route.fulfill({ json: { code: 0, data: { base } } }),
  );
  await page.goto('/home/knowledge?id=old');
  await page.getByRole('button', { name: 'Knowledge base settings' }).click();
  const selects = page.getByRole('combobox');
  await expect(selects.filter({ hasText: 'Tiny' })).toBeVisible();
  await expect(selects.filter({ hasText: 'vector' })).toBeVisible();
  await expect(page.getByText('Advanced options')).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: 'Save', exact: true }),
  ).toBeDisabled();
});

test('a document list refresh during auto-upload does not submit the same file twice', async ({
  page,
}) => {
  const base = {
    uuid: 'docs',
    name: 'Handbook',
    initialized: true,
    retrieval_mode: 'full_text',
    knowledge_engine_plugin_id: engine.plugin_id,
    knowledge_engine: engine,
  };
  await page.route('**/api/v1/knowledge/bases/docs', (route) =>
    route.fulfill({ json: { code: 0, data: { base } } }),
  );
  await page.route('**/api/v1/knowledge/parsers**', (route) =>
    route.fulfill({ json: { code: 0, data: { parsers: [] } } }),
  );
  let releaseList!: () => void;
  const uploading = new Promise<void>((resolve) => {
    releaseList = resolve;
  });
  let uploads = 0;
  let linked = 0;
  await page.route('**/api/v1/knowledge/bases/docs/files', async (route) => {
    await uploading;
    const files = [
      { uuid: 'previous', file_name: 'previous.md', status: 'completed' },
    ];
    await route.fulfill({ json: { code: 0, data: { files } } });
  });
  await page.route(
    '**/api/v1/knowledge/bases/docs/files/artifact',
    async (route) => {
      expect(route.request().postDataJSON()).toEqual({
        artifact_id: 'document',
      });
      linked++;
      await route.fulfill({ json: { code: 0, data: {} } });
    },
  );
  await page.route('**/api/v1/artifacts', async (route) => {
    uploads++;
    releaseList();
    await page
      .locator('nav button[aria-current=true]')
      .filter({ hasText: 'previous.md' })
      .waitFor({ state: 'attached' });
    await route.fulfill({ json: { code: 0, data: { id: 'document' } } });
  });
  await page.goto('/home/knowledge?id=docs');
  await page.getByRole('button', { name: 'Add document' }).click();
  await page.getByRole('menuitem', { name: 'Upload', exact: true }).click();
  await page.locator('#file-upload').setInputFiles({
    name: 'new.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from('# Handbook'),
  });
  await expect.poll(() => linked).toBe(1);
  await expect(page.getByRole('dialog')).toHaveCount(0);
  expect(uploads).toBe(1);
});
