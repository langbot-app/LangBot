import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

test.beforeEach(async ({ page }) => {
  await installLangBotApiMocks(page, { authenticated: true });
});

async function createDraft(page: Page, required = false) {
  const engine = {
    plugin_id: 'langbot-team/LangRAG',
    name: { en_US: 'LangRAG' },
    capabilities: ['text_retrieval'],
    creation_schema: [
      {
        name: 'embedding_model_uuid',
        type: 'embedding-model-selector',
        label: { en_US: 'Embedding Model' },
        required,
        default: '',
      },
      {
        name: 'index_type',
        type: 'select',
        label: { en_US: 'Index Type' },
        default: 'chunk',
        options: [{ name: 'chunk', label: { en_US: 'Chunk' } }],
      },
      {
        name: 'chunk_size',
        type: 'integer',
        label: { en_US: 'Chunk Size' },
        default: 512,
      },
      {
        name: 'overlap',
        type: 'integer',
        label: { en_US: 'Chunk Overlap' },
        default: 50,
      },
    ],
    retrieval_schema: [
      {
        name: 'search_type',
        type: 'select',
        label: { en_US: 'Search Type' },
        default: 'vector',
        options: [{ name: 'vector', label: { en_US: 'Vector' } }],
      },
      {
        name: 'vector_weight',
        type: 'float',
        label: { en_US: 'Vector Weight' },
        default: 0.7,
      },
    ],
  };
  await page.route('**/api/v1/knowledge/engines', (route) =>
    route.fulfill({ json: { code: 0, data: { engines: [engine] } } }),
  );
  await page.goto('/home/knowledge?id=new');
  await page.locator('input[name="name"]').fill('Handbook');
  const save = page.getByRole('button', { name: 'Save', exact: true });
  await save.click();
  const parameters = page.locator('[data-guide="knowledge-engine-parameters"]');
  const model = parameters
    .locator('[data-slot="form-item"]')
    .filter({ hasText: 'Embedding Model' })
    .getByRole('combobox');
  await expect(model).toBeVisible();
  return { model, save, parameters };
}

for (const scenario of ['no models', 'select', 'clear']) {
  test(`LangRAG optional embedding (${scenario})`, async ({ page }) => {
    if (scenario !== 'no models') {
      await page.route('**/api/v1/provider/models/embedding', (route) =>
        route.fulfill({
          json: { code: 0, data: { models: [{ uuid: 'm1', name: 'Tiny' }] } },
        }),
      );
    }
    const { model, save } = await createDraft(page);
    const search = page.getByText('Search Type', { exact: true });
    await expect(model).toHaveText('None');
    await expect(search).toBeHidden();
    if (scenario !== 'no models') {
      await model.click();
      await page.getByRole('option', { name: 'Tiny' }).click();
      await expect(search).toBeVisible();
      await expect(page.getByText('Vector Weight')).toBeVisible();
    }
    if (scenario === 'clear') {
      await model.click();
      await page.getByRole('option', { name: 'None' }).click();
      await expect(search).toBeHidden();
      await expect(page.getByText('Vector Weight')).toBeHidden();
    }
    const request = page.waitForRequest(
      (r) => r.method() === 'PUT' && r.url().includes('/knowledge/bases/'),
    );
    await save.click();
    const vector = scenario === 'select';
    expect((await request).postDataJSON()).toMatchObject({
      initialize_engine: true,
      creation_settings: {
        embedding_model_uuid: vector ? 'm1' : '',
        index_type: 'chunk',
        chunk_size: 512,
        overlap: 50,
      },
      retrieval_settings: { search_type: vector ? 'vector' : 'full_text' },
    });
    await expect(page.getByRole('tab', { name: /Retrieve/ })).toBeVisible();
    await expect(search).toBeVisible({ visible: vector });
  });
}

test('LangRAG keeps chunk settings when collapsed and after reload', async ({
  page,
}) => {
  const { parameters, save } = await createDraft(page);
  const advanced = parameters.getByText(/advanced settings/i);
  const size = parameters.locator('input[name="chunk_size"]');
  const overlap = parameters.locator('input[name="overlap"]');
  await expect(parameters.getByText('Chunking Strategy')).toBeVisible();
  await expect(parameters.getByText('Index Type')).toHaveCount(0);
  await expect(size).toBeHidden();
  await expect(overlap).toBeHidden();
  await advanced.click();
  await expect(size).toHaveValue('512');
  await expect(overlap).toHaveValue('50');
  await size.fill('768');
  await overlap.fill('64');
  await advanced.click();
  await expect(size).toBeHidden();
  await expect(overlap).toBeHidden();
  const request = page.waitForRequest(
    (r) => r.method() === 'PUT' && r.url().includes('/knowledge/bases/'),
  );
  await save.click();
  expect((await request).postDataJSON().creation_settings).toMatchObject({
    index_type: 'chunk',
    chunk_size: 768,
    overlap: 64,
  });
  await expect(page.getByRole('tab', { name: /Retrieve/ })).toBeVisible();
  await page.reload();
  await expect(advanced).toBeVisible();
  await expect(size).toBeHidden();
  await expect(overlap).toBeHidden();
  await advanced.click();
  await expect(size).toHaveValue('768');
  await expect(overlap).toHaveValue('64');
});

test('older LangRAG versions still require a model', async ({ page }) => {
  const { model, save } = await createDraft(page, true);
  await expect(model).toHaveText('Select Embedding Model');
  await expect(page.getByText('Search Type', { exact: true })).toBeVisible();
  await save.click();
  await expect(page.getByText('This field is required')).toBeVisible();
});
