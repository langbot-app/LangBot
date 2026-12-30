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
  },
  retrieval_schema: {
    schema: [
      {
        name: 'top_k',
        type: 'integer',
        label: { en_US: 'Top K' },
        default: 5,
      },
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
      {
        name: 'vector_weight',
        type: 'float',
        label: { en_US: 'Vector Weight' },
        default: 0.7,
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

async function review(page: Page, indexing = true) {
  const next = page.locator('#kb-form').getByRole('button', { name: 'Next' });
  await next.click();
  await expect(page.getByRole('radio', { name: /LangRAG/ })).toBeChecked();
  await next.click();
  if (indexing) {
    await expect(
      page.getByRole('switch', { name: 'Enable vector search' }),
    ).toHaveCount(0);
    await page.getByRole('button', { name: 'Indexing', exact: true }).click();
  }
}

async function reselect(page: Page) {
  await page.locator('#kb-form').getByRole('button', { name: 'Back' }).click();
  await page.getByRole('radio', { name: /LangRAG/ }).click();
  await page.locator('#kb-form').getByRole('button', { name: 'Next' }).click();
}

async function save(page: Page, method: 'POST' | 'PUT') {
  const request = page.waitForRequest(
    (req) => req.method() === method && req.url().includes('/knowledge/bases'),
  );
  if (method === 'POST')
    await page.locator('[data-guide="knowledge-submit"]').click();
  else await page.getByRole('button', { name: 'Save', exact: true }).click();
  return (await request).postDataJSON();
}

test('LangRAG creates a full-text library in one save without loading embedding models', async ({
  page,
}) => {
  const modelRequests: string[] = [];
  page.on('request', (req) => {
    if (req.url().includes('/provider/models/embedding'))
      modelRequests.push(req.url());
  });
  await page.goto('/home/knowledge?id=new');
  await page.locator('input[name="name"]').fill('Handbook');
  await review(page);
  const toggle = page.getByRole('switch', { name: 'Enable vector search' });
  await expect(toggle).toBeVisible();
  await expect(toggle).not.toBeChecked();
  await expect(
    page.getByRole('switch', { name: 'Keep original uploads' }),
  ).not.toBeChecked();
  await expect(page.getByText(/Full-text search \(no embedding/)).toHaveCount(
    0,
  );
  await expect(page.getByText('Advanced options')).toHaveCount(0);
  await expect(page.getByText('Embedding Model', { exact: true })).toHaveCount(
    0,
  );
  await expect(page.getByText('Knowledge engine is required')).toHaveCount(0);
  const tuning = page.getByText('Retrieval tuning', { exact: true });
  await expect(tuning).toBeVisible();
  const fields = page.locator('[data-guide="knowledge-engine-parameters"]');
  const advanced = fields.getByText('Advanced Settings');
  const size = fields.locator('input[name="chunk_size"]');
  const overlap = fields.locator('input[name="overlap"]');
  await expect(fields.getByText('Chunking Strategy')).toBeVisible();
  await expect(fields.getByText('Index Type')).toHaveCount(0);
  await expect(size).toBeHidden();
  await expect(overlap).toBeHidden();
  await expect(page.getByText('Top K')).toBeHidden();
  await advanced.click();
  await expect(size).toHaveValue('512');
  await expect(overlap).toHaveValue('50');
  await size.fill('768');
  await overlap.fill('64');
  await advanced.click();
  await tuning.click();
  await expect(size).toBeHidden();
  await expect(overlap).toBeHidden();
  await expect(page.getByText('Search Type')).toHaveCount(0);
  await expect(page.getByText('Vector Weight')).toHaveCount(0);
  await page.locator('input[name="top_k"]').fill('7');
  await tuning.click();
  await reselect(page);
  expect(await save(page, 'POST')).toMatchObject({
    retain_originals: false,
    creation_settings: {
      embedding_model_uuid: '',
      index_type: 'chunk',
      chunk_size: 768,
      overlap: 64,
    },
    retrieval_settings: { search_type: 'full_text', top_k: 7 },
    defer_initialization: false,
  });
  await expect(
    page.getByText('Knowledge base created.', { exact: true }),
  ).toBeVisible();
  await expect(page.getByText(/Draft saved/)).toHaveCount(0);
  const settings = page.getByRole('button', {
    name: 'Knowledge base settings',
  });
  await expect(settings).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Save', exact: true }),
  ).toBeHidden();
  await expect(toggle).toBeHidden();
  expect(modelRequests).toEqual([]);
  await page.reload();
  await settings.click();
  await expect(advanced).toBeVisible();
  await expect(size).toBeHidden();
  await expect(overlap).toBeHidden();
  await advanced.click();
  await expect(size).toHaveValue('768');
  await expect(overlap).toHaveValue('64');
});

test('vector opt-in requires a model and initializes hybrid search in one save', async ({
  page,
}) => {
  await page.goto('/home/knowledge?id=new');
  await page.locator('input[name="name"]').fill('Handbook');
  await review(page);
  const toggle = page.getByRole('switch', { name: 'Enable vector search' });
  await toggle.click();
  await expect(page.getByText('Leave empty for full-text search.')).toHaveCount(
    0,
  );
  await expect(
    page.locator('[data-guide="knowledge-vector-model"]').getByRole('combobox'),
  ).toBeVisible();
  await page.getByRole('button', { name: 'Create', exact: true }).click();
  await expect(
    page
      .locator('#kb-form')
      .getByText('Embedding model is required for this engine'),
  ).toBeVisible();
  await page
    .locator('[data-guide="knowledge-vector-model"]')
    .getByRole('combobox')
    .click();
  await page.getByRole('option', { name: /Tiny/ }).click();

  await reselect(page);
  await expect(page.getByText('Retrieval tuning')).toBeVisible();
  await expect(page.getByText('Chunk Size')).toBeHidden();
  await expect(toggle).toBeChecked();
  await expect(
    page.getByRole('combobox').filter({ hasText: 'Tiny' }),
  ).toBeVisible();
  await page.getByText('Retrieval tuning').click();
  await expect(page.getByText('Vector Weight')).toBeVisible();
  await expect(
    page.getByRole('combobox').filter({ hasText: 'hybrid' }),
  ).toBeVisible();
  expect(await save(page, 'POST')).toMatchObject({
    creation_settings: { embedding_model_uuid: 'model-1' },
    retrieval_settings: { search_type: 'hybrid' },
    defer_initialization: false,
  });
  await expect(
    page.getByRole('button', { name: 'Knowledge base settings' }),
  ).toBeVisible();
});

test('turning off vector opt-in before creation clears the model and keeps tuning', async ({
  page,
}) => {
  await page.goto('/home/knowledge?id=new');
  await page.locator('input[name="name"]').fill('Handbook');
  await review(page);
  await page.getByRole('switch', { name: 'Keep original uploads' }).click();
  const toggle = page.getByRole('switch', { name: 'Enable vector search' });
  await toggle.click();
  await page
    .locator('[data-guide="knowledge-vector-model"]')
    .getByRole('combobox')
    .click();
  await page.getByRole('option', { name: /Tiny/ }).click();
  await page.getByText('Retrieval tuning').click();
  await page.getByText('Advanced Settings').click();
  await page.locator('input[name=chunk_size]').fill('360');
  await toggle.click();
  await expect(page.getByText('Search Type')).toHaveCount(0);
  await expect(page.getByText('Vector Weight')).toHaveCount(0);
  await expect(page.getByText('Embedding Model', { exact: true })).toHaveCount(
    0,
  );
  expect(await save(page, 'POST')).toMatchObject({
    retain_originals: true,
    creation_settings: { embedding_model_uuid: '', chunk_size: 360 },
    defer_initialization: false,
    retrieval_settings: { search_type: 'full_text' },
  });
});

test('older LangRAG plugins still collect required settings before initialization', async ({
  page,
}) => {
  const oldEngine = {
    ...engine,
    creation_schema: {
      schema: [{ ...engine.creation_schema.schema[0], required: true }],
    },
  };
  await page.route('**/api/v1/knowledge/engines', (route) =>
    route.fulfill({ json: { code: 0, data: { engines: [oldEngine] } } }),
  );
  await page.goto('/home/knowledge?id=new');
  await page.locator('input[name="name"]').fill('Existing engine');
  await review(page, false);
  await expect(
    page.getByRole('switch', { name: 'Enable vector search' }),
  ).toHaveCount(0);
  expect(await save(page, 'POST')).toMatchObject({
    defer_initialization: true,
  });
  await expect(
    page.getByText(/Draft saved. Review the settings/),
  ).toBeVisible();
  await page
    .locator('[data-guide="knowledge-vector-model"]')
    .getByRole('combobox')
    .click();
  await page.getByRole('option', { name: /Tiny/ }).click();
  expect(await save(page, 'PUT')).toMatchObject({
    creation_settings: { embedding_model_uuid: 'model-1' },
    initialize_engine: true,
  });
});

for (const mode of ['legacy', 'vector']) {
  test(`an initialized ${mode} base keeps its existing vector configuration`, async ({
    page,
  }) => {
    const base = {
      uuid: 'old',
      name: 'Legacy',
      initialized: true,
      retrieval_mode: mode,
      retain_originals: true,
      knowledge_engine_plugin_id: engine.plugin_id,
      creation_settings: { embedding_model_uuid: 'model-1' },
      retrieval_settings: { top_k: 9, previous_setting: 'preserve' },
    };
    await page.route('**/api/v1/knowledge/bases/old', (route) =>
      route.fulfill({ json: { code: 0, data: { base } } }),
    );
    await page.goto('/home/knowledge?id=old');
    await page.getByRole('button', { name: 'Knowledge base settings' }).click();
    await expect(
      page.getByRole('switch', { name: 'Enable vector search' }),
    ).toHaveCount(0);
    await expect(
      page.getByText(
        'This legacy knowledge base uses its original vector index.',
      ),
    ).toBeVisible();
    await expect(
      page.getByText(/reading adjacent passages and switching vector indexing/),
    ).toBeVisible();
    const selects = page.getByRole('combobox');
    await expect(selects.filter({ hasText: 'Tiny' })).toBeVisible();
    // Retrieval settings stay open; indexing parameters are read-only.
    await expect(page.getByText('Search Type')).toBeVisible();
    await expect(selects.filter({ hasText: 'vector' })).toBeVisible();
    await expect(page.getByText('Chunking Strategy')).toBeVisible();
    const indexing = page.getByText('Advanced Settings', { exact: true });
    await indexing.click();
    await expect(page.locator('input[name="chunk_size"]')).toBeDisabled();
    await indexing.click();
    await expect(page.getByText('Advanced options')).toHaveCount(0);
    await expect(
      page.getByRole('button', { name: 'Save', exact: true }),
    ).toBeDisabled();
    const originals = page.getByRole('switch', {
      name: 'Keep original uploads',
    });
    await expect(originals).toBeChecked();
    await originals.click();
    expect(await save(page, 'PUT')).toEqual({ retain_originals: false });
    await page.locator('input[name="description"]').fill('Revised description');
    expect(await save(page, 'PUT')).toEqual({
      description: 'Revised description',
    });
    await page.locator('input[name="top_k"]').fill('8');
    const patch = await save(page, 'PUT');
    expect(patch).not.toHaveProperty('creation_settings');
    expect(patch.retrieval_settings).toMatchObject({
      top_k: 8,
      previous_setting: 'preserve',
    });
    expect(patch.retrieval_settings.search_type ?? 'vector').toBe('vector');
  });
}

test('a document list refresh during upload does not submit the same file twice', async ({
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
  let releaseList!: () => void;
  const uploading = new Promise<void>((resolve) => {
    releaseList = resolve;
  });
  let uploads = 0;
  let linked = 0;
  await page.route(
    '**/api/v1/knowledge/bases/docs/files/previous/chunks?**',
    (route) =>
      route.fulfill({ json: { code: 0, data: { items: [], total: 0 } } }),
  );
  await page.route('**/api/v1/knowledge/bases/docs/files', async (route) => {
    if (route.request().method() === 'POST') {
      expect(route.request().postDataJSON()).toEqual({ file_id: 'document' });
      linked++;
      return route.fulfill({ json: { code: 0, data: { task_id: 9 } } });
    }
    await uploading;
    const files = [
      { uuid: 'previous', file_name: 'previous.md', status: 'completed' },
    ];
    await route.fulfill({ json: { code: 0, data: { files } } });
  });
  await page.route('**/api/v1/files/documents', async (route) => {
    uploads++;
    releaseList();
    await page
      .locator('nav button[aria-current=true]')
      .filter({ hasText: 'previous.md' })
      .waitFor({ state: 'attached' });
    await route.fulfill({ json: { code: 0, data: { file_id: 'document' } } });
  });
  await page.goto('/home/knowledge?id=docs');
  await page.getByRole('button', { name: 'Upload' }).click();
  await page.locator('#file-upload').setInputFiles({
    name: 'new.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from('# Handbook'),
  });
  await page
    .getByRole('dialog')
    .getByRole('button', { name: 'Upload', exact: true })
    .click();
  await expect.poll(() => linked).toBe(1);
  await expect(page.getByRole('dialog')).toHaveCount(0);
  expect(uploads).toBe(1);
});

test('a rejected vector change keeps the other saved settings and retries only the index', async ({
  page,
}) => {
  const path = '**/api/v1/knowledge/bases/partial';
  const updates: Record<string, unknown>[] = [];
  let attempts = 0;
  await page.route(path, async (route) => {
    if (route.request().method() === 'PUT') {
      updates.push(route.request().postDataJSON());
      return route.fulfill({ json: { code: 0, data: { uuid: 'partial' } } });
    }
    return route.fulfill({
      json: {
        code: 0,
        data: {
          base: {
            uuid: 'partial',
            name: 'Initial',
            initialized: true,
            knowledge_engine_plugin_id: engine.plugin_id,
            knowledge_engine: engine,
            retrieval_mode: 'full_text',
            retrieval_settings: { search_type: 'full_text' },
          },
        },
      },
    });
  });
  await page.route(path + '/vector-index', async (route) => {
    if (route.request().method() === 'PUT') {
      attempts++;
      return route.fulfill({
        status: 409,
        json: {
          code: 'knowledge_vector_index_conflict',
          msg: 'Document processing is pending',
        },
      });
    }
    return route.fulfill({
      json: { code: 0, data: { status: 'idle', enabled: false } },
    });
  });
  await page.goto('/home/knowledge?id=partial');
  await page.getByRole('button', { name: 'Knowledge base settings' }).click();
  const originals = page.getByRole('switch', { name: 'Keep original uploads' });
  const keepOriginals = !(await originals.isChecked());
  await originals.click();
  await page.getByRole('switch', { name: 'Enable vector search' }).click();
  await page
    .locator('[data-guide="knowledge-vector-model"]')
    .getByRole('combobox')
    .click();
  await page.getByRole('option', { name: 'Tiny', exact: true }).click();
  const button = page.getByRole('button', { name: 'Save', exact: true });
  await button.click();
  await expect(page.getByText(/Other settings were saved/)).toBeVisible();
  await expect(button).toBeEnabled();
  await button.click();
  await expect.poll(() => attempts).toBe(2);
  expect(updates).toEqual([{ retain_originals: keepOriginals }]);
});

test('an initialized LangRAG library builds, retries and removes its index from settings', async ({
  page,
}) => {
  let enabled = false;
  let target: boolean | null = null;
  let phase = 'idle';
  const changes: unknown[] = [];
  const status = () => ({
    enabled,
    status: phase,
    target_enabled: target,
    processed: 2,
    total: 5,
    embedding_model_uuid: enabled || target ? 'model-1' : null,
    error: phase === 'failed' ? 'failed' : null,
  });
  await page.route('**/api/v1/knowledge/bases/toggle', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          base: {
            uuid: 'toggle',
            name: 'KB',
            initialized: true,
            knowledge_engine_plugin_id: engine.plugin_id,
            knowledge_engine: engine,
            retrieval_mode: enabled ? 'hybrid' : 'full_text',
            creation_settings: enabled
              ? { embedding_model_uuid: 'model-1' }
              : {},
            retrieval_settings: {
              search_type: enabled ? 'hybrid' : 'full_text',
            },
          },
        },
      },
    }),
  );
  await page.route(
    '**/api/v1/knowledge/bases/toggle/vector-index',
    async (route) => {
      if (route.request().method() === 'PUT') {
        const body = route.request().postDataJSON();
        changes.push(body);
        target = body.enabled;
        phase = target ? 'enabling' : 'disabling';
      }
      await route.fulfill({ json: { code: 0, data: status() } });
    },
  );
  await page.goto('/home/knowledge?id=toggle');
  const settings = page.getByRole('button', {
    name: 'Knowledge base settings',
  });
  await settings.click();
  const toggle = page.getByRole('switch', { name: 'Enable vector search' });
  const saveButton = page.getByRole('button', { name: 'Save', exact: true });
  await expect(toggle).not.toBeChecked();
  await toggle.click();
  await saveButton.click();
  await expect(
    page
      .locator('#kb-form')
      .getByText('Embedding model is required for this engine'),
  ).toBeVisible();
  await page
    .locator('[data-guide="knowledge-vector-model"]')
    .getByRole('combobox')
    .click();
  await page.getByRole('option', { name: 'Tiny', exact: true }).click();
  await saveButton.click();
  await expect(page.getByRole('progressbar')).toHaveAttribute('value', '2');
  await expect(
    page.getByText('Knowledge base updated successfully'),
  ).toHaveCount(0);
  await expect(toggle).toBeDisabled();
  await page.keyboard.press('Escape');
  await settings.click();
  await expect(page.getByRole('progressbar')).toBeVisible();
  phase = 'failed';
  await expect(page.getByText('The vector index update failed.')).toBeVisible();
  await page.getByRole('button', { name: 'Retry', exact: true }).click();
  await expect(page.getByRole('progressbar')).toBeVisible();
  enabled = true;
  phase = 'idle';
  await expect(toggle).toBeEnabled();
  await expect(toggle).toBeChecked();
  await toggle.click();
  await expect(page.getByText(/Saving removes the vector index/)).toBeVisible();
  await saveButton.click();
  await expect(page.getByText('Removing vector index…')).toBeVisible();
  enabled = false;
  phase = 'idle';
  await expect(toggle).toBeEnabled();
  await expect(toggle).not.toBeChecked();
  expect(changes).toEqual([
    { enabled: true, embedding_model_uuid: 'model-1' },
    { enabled: true, embedding_model_uuid: 'model-1' },
    { enabled: false },
  ]);
});

test('an upgraded base can disable inherited vision without changing its index', async ({
  page,
}) => {
  const upgraded = {
    ...engine,
    creation_schema: {
      schema: [
        ...engine.creation_schema.schema,
        {
          name: 'enable_vision',
          type: 'boolean',
          label: { en_US: 'Enable Vision' },
          default: false,
        },
        {
          name: 'vision_llm_model_uuid',
          type: 'llm-model-selector',
          label: { en_US: 'Vision Model' },
          default: '',
          show_if: { field: 'enable_vision', operator: 'eq', value: true },
        },
      ],
    },
  };
  const base = {
    uuid: 'old',
    name: 'Upgraded',
    initialized: true,
    retrieval_mode: 'legacy',
    knowledge_engine_plugin_id: engine.plugin_id,
    creation_settings: {
      embedding_model_uuid: 'model-1',
      enable_vision: true,
      vision_llm_model_uuid: 'vision-1',
    },
    retrieval_settings: { top_k: 9 },
  };
  await page.route('**/api/v1/knowledge/engines', (route) =>
    route.fulfill({ json: { code: 0, data: { engines: [upgraded] } } }),
  );
  await page.route('**/api/v1/knowledge/bases/old', (route) =>
    route.fulfill({ json: { code: 0, data: { base } } }),
  );
  await page.goto('/home/knowledge?id=old');
  await page.getByRole('button', { name: 'Knowledge base settings' }).click();
  const vision = page
    .locator('[data-slot="form-item"]')
    .filter({ hasText: 'Enable Vision' })
    .getByRole('switch');
  await expect(vision).toBeChecked();
  await expect(
    page.getByRole('button', { name: 'Save', exact: true }),
  ).toBeDisabled();
  await vision.click();
  await expect(page.getByText('Vision Model')).toBeHidden();
  expect(await save(page, 'PUT')).toEqual({
    creation_settings: {
      enable_vision: false,
      vision_llm_model_uuid: 'vision-1',
    },
  });
});

test('create with the reviewed defaults without opening the indexing controls', async ({
  page,
}) => {
  await page.goto('/home/knowledge?id=new');
  await page.locator('input[name=name]').fill('Handbook');
  await review(page, false);
  const form = page.locator('#kb-form');
  await expect(form.getByText(/Full-text search works/)).toBeVisible();
  await expect(form.getByRole('button', { name: 'Indexing' })).toHaveAttribute(
    'aria-expanded',
    'false',
  );
  await expect(
    form.getByRole('button', { name: 'Create', exact: true }),
  ).toBeEnabled();
  expect(await save(page, 'POST')).toMatchObject({
    name: 'Handbook',
    retain_originals: false,
    defer_initialization: false,
    retrieval_settings: { search_type: 'full_text' },
  });
});

test('a direct creation link still enforces the knowledge base quota', async ({
  page,
}) => {
  await page.route('**/api/v1/system/info', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          version: 'quota-check',
          edition: 'community',
          wizard_status: 'completed',
          limitation: { max_knowledge_bases: 0 },
        },
      },
    }),
  );
  await page.goto('/home/knowledge?id=new');
  const form = page.locator('#kb-form');
  await form.locator('input[name=name]').fill('At the limit');
  await expect(form.getByRole('status')).toContainText(
    'knowledge base limit (0)',
  );
  await expect(form.getByRole('button', { name: 'Next' })).toBeDisabled();
  await form.locator('input[name=name]').press('Enter');
  await expect(form.locator('[data-guide=knowledge-engine]')).toHaveCount(0);
  await form.getByRole('button', { name: 'Cancel' }).click();
  await expect(page).toHaveURL('/home/knowledge');
});
