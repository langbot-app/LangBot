import { expect, test, type Page } from './observed';
import { api, openApp, restartCore } from './stack';

const source = process.env.LANGBOT_SHARING_SOURCE!;
const runner = process.env.LANGBOT_SHARING_RUNNER!;
const model = process.env.LANGBOT_SHARING_MODEL!;
const initial = 'Answer in English.';
const shipping = 'Include the tracking number.';
const prompts = '/api/v1/space-share/prompts';
const pipelines = '/api/v1/pipelines/';
const workflows = '/api/v1/workflows';

const libraryButton = (page: Page) =>
  page.getByRole('button', { name: 'Prompt library', exact: true });
const systemPrompt = (page: Page) =>
  libraryButton(page).locator('../..').locator('textarea').first();

async function openCopy(page: Page) {
  const { uuid } = await api(
    page.request,
    'POST',
    pipelines + source + '/copy',
    {},
  );
  expect(uuid).toBeTruthy();
  expect(uuid).not.toBe(source);
  await openApp(page, '/home/pipelines?id=' + uuid);
  await expect(systemPrompt(page)).toHaveValue(initial);
  return uuid as string;
}

async function savedPrompt(page: Page, id: string, expected: string) {
  const { pipeline } = await api(page.request, 'GET', pipelines + id);
  expect(pipeline.config.ai.runner.id).toBe(runner);
  const config = pipeline.config.ai.runner_config[runner];
  expect(config.model.primary).toBe(model);
  expect(config.prompt).toEqual([{ role: 'system', content: expected }]);
}

async function openLibrary(page: Page) {
  const [catalogue, favorites] = await Promise.all([
    page.waitForResponse(
      (r) => new URL(r.url()).pathname === prompts + '/library',
    ),
    page.waitForResponse(
      (r) => new URL(r.url()).pathname === prompts + '/favorites',
    ),
    libraryButton(page).click(),
  ]);
  expect(new URL(catalogue.url()).searchParams.get('kind')).toBe('messaging');
  expect(await catalogue.json()).toMatchObject({ code: 0, data: { total: 1 } });
  expect(await favorites.json()).toEqual(
    expect.objectContaining({
      code: 0,
      data: { available: false, prompts: [], prompt_ids: [] },
    }),
  );
  const dialog = page.getByRole('dialog', { name: 'Prompt library' });
  await expect(dialog.getByText(shipping, { exact: true })).toBeVisible();
  await expect(
    dialog.getByTitle('Bind a LangBot Account to favorite prompts'),
  ).toBeDisabled();
  return dialog;
}

async function applyTemplate(page: Page, label: string) {
  const [use] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' &&
        r.url().endsWith(prompts + '/library/desk/shipping/use'),
    ),
    page.getByRole('button', { name: label, exact: true }).last().click(),
  ]);
  expect((await use.json()).code).toBe(0);
  await expect(
    page.getByRole('dialog', { name: 'Prompt library' }),
  ).toHaveCount(0);
}

test('search the prompt library across kinds without changing the open chat', async ({
  page,
}) => {
  const id = await openCopy(page);
  const dialog = await openLibrary(page);
  await dialog.getByText('Agent', { exact: true }).first().click();
  await expect(
    dialog.getByText('Count the boxes.', { exact: true }),
  ).toBeVisible();
  await expect(dialog.getByText(shipping, { exact: true })).toHaveCount(0);
  await dialog.getByText('Messaging', { exact: true }).first().click();
  await expect(dialog.getByText(shipping, { exact: true })).toBeVisible();
  const query = dialog.getByPlaceholder(
    'Search name, description, tags or text',
  );
  await query.fill('missing');
  await query.press('Enter');
  await expect(
    dialog.getByText('No matching prompts', { exact: true }),
  ).toBeVisible();
  await expect(
    dialog.getByRole('button', { name: 'Append to current prompt' }),
  ).toHaveCount(0);
  await query.fill('  Shipping  ');
  await query.press('Enter');
  await expect(dialog.getByText(shipping, { exact: true })).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(systemPrompt(page)).toHaveValue(initial);
  await savedPrompt(page, id, initial);
});

test('cancel a prompt replacement then discard the confirmed draft on reload', async ({
  page,
}) => {
  const id = await openCopy(page);
  const library = await openLibrary(page);
  const replace = library.getByRole('button', {
    name: 'Replace current prompt',
  });
  const confirm = page.getByRole('alertdialog', {
    name: 'Replace the current prompt?',
  });
  await replace.click();
  await confirm.getByRole('button', { name: 'Cancel' }).click();
  await expect(confirm).toHaveCount(0);
  await expect(library).toBeVisible();
  await replace.click();
  await expect(confirm).toBeVisible();
  await applyTemplate(page, 'Replace current prompt');
  await expect(systemPrompt(page)).toHaveValue(shipping);
  await savedPrompt(page, id, initial);
  await page.reload();
  await expect(systemPrompt(page)).toHaveValue(initial);
});

async function preview(
  page: Page,
  endpoint: string,
  open: () => Promise<void>,
) {
  const submissions: string[] = [];
  page.on('request', (r) => {
    if (r.method() === 'POST' && new URL(r.url()).pathname === endpoint)
      submissions.push(r.method());
  });
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' &&
        new URL(r.url()).pathname === endpoint + '/preview',
    ),
    open(),
  ]);
  const body = await response.json();
  expect(body.code).toBe(0);
  const dialog = page.getByRole('dialog');
  await expect(
    dialog.getByText('LangBot Account required', { exact: true }),
  ).toBeVisible();
  await expect(
    dialog.getByRole('button', { name: 'Submit for review' }),
  ).toBeDisabled();
  await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(submissions).toEqual([]);
  return body.data;
}

test('preview prompt draft variables once in input order without publishing or saving', async ({
  page,
}) => {
  const id = await openCopy(page);
  const draft = 'Draft only: {{ depot }} to {{city}}, return to {{depot}}.';
  await systemPrompt(page).fill(draft);
  const data = await preview(page, prompts, () =>
    page.getByRole('button', { name: 'Share', exact: true }).click(),
  );
  expect(data.payload.kind).toBe('messaging');
  expect(data.payload.messages).toEqual([{ role: 'system', content: draft }]);
  expect(data.payload.variables).toEqual([
    { name: 'depot', description: '' },
    { name: 'city', description: '' },
  ]);
  await expect(systemPrompt(page)).toHaveValue(draft);
  await savedPrompt(page, id, initial);
});

test('append a library prompt and use both saved instructions after a Core restart', async ({
  page,
}) => {
  const id = await openCopy(page);
  await openLibrary(page);
  await applyTemplate(page, 'Append to current prompt');
  const expected = initial + '\n\n' + shipping;
  await expect(systemPrompt(page)).toHaveValue(expected);
  await savedPrompt(page, id, initial);
  const [saved] = await Promise.all([
    page.waitForResponse(
      (r) => r.request().method() === 'PUT' && r.url().endsWith(pipelines + id),
    ),
    page.getByRole('button', { name: 'Save', exact: true }).click(),
  ]);
  expect((await saved.json()).code).toBe(0);
  await page.goto('about:blank');
  await restartCore();
  await page.goto('/home/pipelines?id=' + id);
  await expect(systemPrompt(page)).toHaveValue(expected);
  await savedPrompt(page, id, expected);
  await savedPrompt(page, source, initial);
  const input = page.getByPlaceholder('Send Private Chat message...');
  await expect(input).toBeEnabled({ timeout: 25000 });
  await input.fill('Check parcel XY17');
  await input.press('Enter');
  await expect(
    page.getByText('Parcel route confirmed.', { exact: true }),
  ).toBeVisible({ timeout: 25000 });
});

async function previewWorkflow(page: Page, id: string) {
  await page
    .locator('header')
    .first()
    .getByRole('button', { name: 'More', exact: true })
    .click();
  return preview(page, '/api/v1/space-share/workflows/' + id, () =>
    page.getByTestId('workflow-share-space').click(),
  );
}

test('workflow preview removes the local model binding while the saved graph retains it', async ({
  page,
  request,
}) => {
  const graph = {
    nodes: [
      {
        id: 'start',
        type: 'start',
        name: 'Start',
        config: { type: 'message' },
      },
      {
        id: 'lookup',
        type: 'llm',
        name: 'Lookup',
        config: { model_uuid: model, prompt: 'Check {{ trigger.text }}' },
      },
      {
        id: 'answer',
        type: 'reply',
        name: 'Answer',
        config: { text: '{{ lookup.text }}' },
      },
    ],
    edges: [
      { from: 'start', to: 'lookup' },
      { from: 'lookup', to: 'answer' },
    ],
  };
  const { workflow } = await api(request, 'POST', workflows, {
    name: 'Shipping assistant',
    graph,
  });
  const path = workflows + '/' + workflow.uuid;
  const before = (await api(request, 'GET', path)).workflow.graph;
  expect(before).toMatchObject(graph);
  await openApp(page, '/home/workflows?id=' + workflow.uuid);
  await expect(page.getByTestId('step-lookup')).toBeVisible();
  const data = await previewWorkflow(page, workflow.uuid);
  expect(data.cleared).toContainEqual({
    node_id: 'lookup',
    field: 'model_uuid',
  });
  expect(data.payload.graph.nodes).toMatchObject([
    { id: 'start' },
    {
      id: 'lookup',
      config: { model_uuid: '', prompt: 'Check {{ trigger.text }}' },
    },
    { id: 'answer', config: { text: '{{ lookup.text }}' } },
  ]);
  expect(JSON.stringify(data.payload.graph)).not.toContain(model);
  expect((await api(request, 'GET', path)).workflow.graph).toEqual(before);
});

test('workflow sharing previews the saved graph and preserves a pending step in the editor', async ({
  page,
  request,
}) => {
  const graph = {
    nodes: [
      {
        id: 'start',
        type: 'start',
        name: 'Start',
        config: { type: 'message' },
      },
      {
        id: 'answer',
        type: 'reply',
        name: 'Answer',
        config: { text: 'North gate' },
      },
    ],
    edges: [{ from: 'start', to: 'answer' }],
  };
  const { workflow } = await api(request, 'POST', workflows, {
    name: 'Visitor map',
    graph,
  });
  await openApp(page, '/home/workflows?id=' + workflow.uuid);
  await page.getByTestId('step-answer').click({ position: { x: 100, y: 20 } });
  await page
    .getByTestId('step-actions')
    .getByRole('button', { name: 'Duplicate' })
    .click();
  const draft = page.getByTestId('step-reply_1');
  await expect(draft).toBeVisible();
  const data = await previewWorkflow(page, workflow.uuid);
  expect(data.payload.graph).toMatchObject(graph);
  await expect(draft).toBeVisible();
  expect(
    (await api(request, 'GET', workflows + '/' + workflow.uuid)).workflow.graph,
  ).toMatchObject(graph);
  await page.reload();
  await expect(page.getByTestId('step-answer')).toBeVisible();
  await expect(draft).toHaveCount(0);
});
