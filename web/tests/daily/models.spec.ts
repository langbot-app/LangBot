import { expect, test, type Locator, type Page } from './observed';
import { api, openApp, restartCore } from './stack';

const dialog = process.env.LANGBOT_DIALOG_PIPELINE!;
const retry = process.env.LANGBOT_RETRY_PIPELINE!;
const reply = (page: Page, token: string, result = 'Accepted') =>
  page.getByText(`${result} GROUP_ACK=${token}`, { exact: true });

// The model checks the previous user turn and assistant acknowledgement in
// the actual prompt. A first turn rejects old or foreign conversation markers.
async function turn(
  page: Page,
  group: string,
  token: string,
  previous?: string,
) {
  const input = page.getByPlaceholder('Send Private Chat message...');
  await expect(input).toBeEnabled({ timeout: 25_000 });
  await input.fill(
    `LB_GROUP=${group} LB_TURN=${previous ? 2 : 1} LB_TOKEN=${token} LB_PREVIOUS=${previous ?? 'none'}`,
  );
  await input.press('Enter');
  await expect(
    reply(page, token, group === 'retry' ? 'Recovered' : 'Accepted'),
  ).toBeVisible({ timeout: 25_000 });
}

test('continue a LocalAgent conversation after reloading the browser', async ({
  page,
}) => {
  await openApp(page, `/home/pipelines?id=${dialog}`);
  await turn(page, 'reload', 'aa01');
  await page.reload();
  await expect(reply(page, 'aa01')).toBeVisible();
  await turn(page, 'reload', 'aa02', 'aa01');
  await expect(page.locator('.user-message-bubble')).toHaveCount(2);
});

test('two tabs on one pipeline keep separate model histories and replies', async ({
  page,
  context,
}) => {
  const other = await context.newPage();
  await Promise.all(
    [page, other].map((tab) => openApp(tab, `/home/pipelines?id=${dialog}`)),
  );
  await Promise.all([turn(page, 'east', 'bb01'), turn(other, 'west', 'cc01')]);
  await Promise.all([
    turn(page, 'east', 'bb02', 'bb01'),
    turn(other, 'west', 'cc02', 'cc01'),
  ]);
  await expect(page.getByText(/GROUP_ACK=cc/)).toHaveCount(0);
  await expect(other.getByText(/GROUP_ACK=bb/)).toHaveCount(0);
});

test('a retried model request produces one reply and one history entry', async ({
  page,
}) => {
  await openApp(page, `/home/pipelines?id=${retry}`);
  await turn(page, 'retry', 'dd01');
  const history = page.waitForResponse(
    (r) =>
      new URL(r.url()).pathname ===
      `/api/v1/pipelines/${retry}/ws/messages/person`,
  );
  await page.reload();
  expect((await (await history).json()).data.messages).toMatchObject([
    { role: 'user' },
    { role: 'assistant', is_final: true },
  ]);
  await expect(reply(page, 'dd01', 'Recovered')).toBeVisible();
});

test('LocalAgent resumes a conversation after Core restarts', async ({
  page,
}) => {
  await openApp(page, `/home/pipelines?id=${dialog}`);
  await turn(page, 'restart', 'ee01');
  await restartCore();
  await turn(page, 'restart', 'ee02', 'ee01');
});

test('reset a debug conversation and start with empty model history', async ({
  page,
  context,
}) => {
  const ws = `/api/v1/pipelines/${dialog}/ws`;
  const connected = page.waitForEvent(
    'websocket',
    (socket) => new URL(socket.url()).pathname === ws + '/connect',
  );
  await openApp(page, `/home/pipelines?id=${dialog}`);
  const session = new URL((await connected).url()).searchParams.get(
    'session_id',
  );
  expect(session).toBeTruthy();
  const history = async () =>
    (
      await api(
        page.request,
        'GET',
        ws + '/messages/person?session_id=' + session,
      )
    ).messages;
  await turn(page, 'reset', 'ff01');
  await expect
    .poll(history)
    .toMatchObject([{ role: 'user' }, { role: 'assistant', is_final: true }]);
  const neighbor = await context.newPage();
  await openApp(neighbor, `/home/pipelines?id=${dialog}`);
  await turn(neighbor, 'neighbor', 'ab01');
  const reset = page.waitForResponse((r) => {
    const url = new URL(r.url());
    return (
      r.request().method() === 'POST' &&
      url.pathname === ws + '/reset/person' &&
      url.searchParams.get('session_id') === session
    );
  });
  await page
    .getByRole('button', { name: 'Reset Conversation', exact: true })
    .click();
  expect((await (await reset).json()).code).toBe(0);
  expect(await history()).toEqual([]);
  await expect(reply(page, 'ff01')).toHaveCount(0);
  await turn(page, 'reset', 'ff02');
  await turn(neighbor, 'neighbor', 'ab02', 'ab01');
  await page.reload();
  await expect(reply(page, 'ff02')).toBeVisible();
  await expect(reply(page, 'ff01')).toHaveCount(0);
});

const modelSettings = '/home?action=showModelSettings';
const modelRoot = '/api/v1/provider/models/';
const gatewayId = process.env.LANGBOT_MODEL_GATEWAY!;
const provider = (page: Page, name = 'Local model gateway') =>
  page.locator('[data-slot="card"]').filter({ hasText: name });
const popup = (page: Page) => page.locator('[data-slot="popover-content"]');
const button = (scope: Locator, name: string) =>
  scope.getByRole('button', { name, exact: true });
const modelRow = (card: Locator, name: string) =>
  card.locator('div[data-slot="popover-trigger"]').filter({ hasText: name });

async function gatewayModels(page: Page, kind: string) {
  const { models } = await api(
    page.request,
    'GET',
    modelRoot + kind + '?provider_uuid=' + gatewayId,
  );
  return models.map((item: { name: string }) => item.name).sort();
}

async function openDraft(page: Page, tab: string) {
  await openApp(page, modelSettings);
  await button(provider(page), 'Add').click();
  const editor = popup(page);
  await editor.getByRole('tab', { name: tab, exact: true }).click();
  return editor;
}

async function probe(editor: Locator) {
  await button(editor, 'Test').click();
  await expect(editor.getByRole('button', { name: /^\d+\.\d+s$/ })).toBeVisible(
    { timeout: 20_000 },
  );
}

for (const [kind, tab, type] of [
  ['embedding', 'Embedding', 'text embedding'],
  ['rerank', 'Rerank', 'rerank'],
  ['asr', 'ASR', 'speech recognition'],
  ['tts', 'TTS', 'text to speech'],
]) {
  test(`create, retest and remove a ${type} model without changing its provider`, async ({
    page,
  }) => {
    const path = modelRoot + kind;
    const original = `browser-${kind}-v1`;
    const revised = `browser-${kind}-v2`;
    const editor = await openDraft(page, tab);
    const input = editor.getByPlaceholder('Model Name');
    await input.fill(original);
    if (kind === 'tts') {
      await button(editor, 'Add Parameter').click();
      await editor.getByPlaceholder('Key Name').fill('voice');
      await editor.getByPlaceholder('Value', { exact: true }).fill('alloy');
    }
    await probe(editor);
    expect(await gatewayModels(page, kind)).not.toContain(original);
    const created = page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' && new URL(r.url()).pathname === path,
    );
    await button(editor, 'Add').click();
    const { uuid } = (await (await created).json()).data;
    await expect(editor).toHaveCount(0);
    const card = provider(page);
    const expand = button(card, 'Expand');
    await expand.click();
    await card.getByText(original, { exact: true }).click();
    await input.fill(revised);
    await button(editor, 'Save').click();
    await expect(editor).toHaveCount(0);
    await page.reload();
    await expand.click();
    const row = modelRow(card, revised);
    await row.click();
    await expect(input).toHaveValue(revised);
    await probe(editor);
    await page.keyboard.press('Escape');
    await expect(editor).toHaveCount(0);

    const remove = row.locator('button:has(svg.lucide-trash-2)');
    await remove.click();
    await button(editor, 'Cancel').click();
    await expect(editor).toHaveCount(0);
    expect(
      (await api(page.request, 'GET', path + '/' + uuid)).model,
    ).toMatchObject({
      name: revised,
      provider_uuid: gatewayId,
    });
    await remove.click();
    await button(editor, 'Delete').click();
    await expect(row).toHaveCount(0);
    const remaining = await gatewayModels(page, kind);
    expect(remaining).not.toContain(original);
    expect(remaining).not.toContain(revised);
    const saved = await api(
      page.request,
      'GET',
      '/api/v1/provider/providers/' + gatewayId,
    );
    expect(saved.provider).toMatchObject({
      name: 'Local model gateway',
      requester: 'new-api-chat-completions',
    });
  });
}

test('correct a rejected rerank probe without saving either draft', async ({
  page,
}) => {
  const before = await gatewayModels(page, 'rerank');
  const editor = await openDraft(page, 'Rerank');
  const name = editor.getByPlaceholder('Model Name');
  await name.fill('retired-ranker');
  await button(editor, 'Test').click();
  await expect(editor.getByRole('alert')).toContainText('Ranker retired');
  await expect(name).toHaveValue('retired-ranker');
  await name.fill('new-ranker');
  await probe(editor);
  await expect(editor.getByRole('alert')).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(editor).toHaveCount(0);
  expect(await gatewayModels(page, 'rerank')).toEqual(before);
});

test('scan a local catalogue and import only the selected models once', async ({
  page,
}) => {
  await openApp(page, modelSettings);
  const scan = button(provider(page), 'Scan Models');
  const editor = popup(page);
  const select = (name: string) =>
    editor
      .getByText(name, { exact: true })
      .locator('../..')
      .getByRole('checkbox');
  const scanResponse = page.waitForResponse((r) =>
    new URL(r.url()).pathname.endsWith('/scan-models'),
  );
  await scan.click();
  const scanned = (await (await scanResponse).json()).data.models.find(
    (item: { name: string }) => item.name === 'catalogue-chat',
  );
  expect(scanned).toMatchObject({ type: 'llm' });
  expect(scanned).not.toHaveProperty('abilities');
  expect(scanned).not.toHaveProperty('llm_abilities');
  await select('catalogue-chat').check();
  await select('catalogue-vector').check();
  await select('catalogue-score').check();
  await expect(select('catalogue-voice')).not.toBeChecked();
  await button(editor, 'Add Selected').click();
  await expect(editor).toHaveCount(0);
  await page.reload();
  await scan.click();
  for (const name of [
    'catalogue-chat',
    'catalogue-vector',
    'catalogue-score',
  ]) {
    await expect(select(name)).toBeChecked();
    await expect(select(name)).toBeDisabled();
  }
  await expect(select('catalogue-voice')).toBeEnabled();
  await expect(button(editor, 'Add Selected')).toBeDisabled();
  expect(await gatewayModels(page, 'embedding')).toEqual(['catalogue-vector']);
  expect(await gatewayModels(page, 'rerank')).toEqual(['catalogue-score']);
  expect(await gatewayModels(page, 'tts')).not.toContain('catalogue-voice');
  const catalogue = await api(
    page.request,
    'GET',
    modelRoot + 'llm?provider_uuid=' + gatewayId,
  );
  expect(catalogue.models).toMatchObject([{ name: 'catalogue-chat' }]);
  await page.keyboard.press('Escape');
  // A custom alias can still have a legacy level in advanced parameters.
  const extra = { stop: ['end', 'stop'], seed: null, temperature: 0.3 };
  await api(
    page.request,
    'PUT',
    modelRoot + 'llm/' + catalogue.models[0].uuid,
    {
      extra_args: { ...extra, reasoning_config: { level: 'high' } },
    },
  );
  await page.reload();
  const card = provider(page);
  await button(card, 'Expand').click();
  await modelRow(card, 'catalogue-chat').click();
  await editor
    .getByRole('button', { name: /High.*Use provider default/ })
    .click();
  await editor.getByPlaceholder('Model Name').fill('renamed-chat');
  const edited = page.waitForRequest(
    (r) =>
      r.method() === 'PUT' &&
      new URL(r.url()).pathname.startsWith(modelRoot + 'llm/'),
  );
  await button(editor, 'Save').click();
  const body = (await edited).postDataJSON();
  expect(body).not.toHaveProperty('abilities');
  expect(body).not.toHaveProperty('llm_abilities');
  await expect(editor).toHaveCount(0);
  await page.reload();
  await button(card, 'Expand').click();
  await expect(modelRow(card, 'renamed-chat')).toBeVisible();
  const { models } = await api(
    page.request,
    'GET',
    modelRoot + 'llm?provider_uuid=' + gatewayId,
  );
  expect(models).toHaveLength(1);
  const { model } = await api(
    page.request,
    'GET',
    modelRoot + 'llm/' + models[0].uuid,
  );
  for (const item of [models[0], model]) {
    expect(item.extra_args).toEqual(extra);
    expect(item).toMatchObject({
      uuid: catalogue.models[0].uuid,
      name: 'renamed-chat',
      provider_uuid: gatewayId,
      reasoning_config: { level: 'provider_default' },
    });
    expect(item).not.toHaveProperty('abilities');
    expect(item).not.toHaveProperty('llm_abilities');
  }
});

test('switch the starred chat model and clear it after reload', async ({
  page,
}) => {
  await openApp(page, modelSettings);
  const card = provider(page, 'Debug chat provider');
  const expand = button(card, 'Expand');
  const first = modelRow(card, 'browser-dialog').getByRole('button', {
    name: /star model/i,
  });
  const second = modelRow(card, 'browser-retry').getByRole('button', {
    name: /star model/i,
  });
  const starred = async () =>
    (await api(page.request, 'GET', modelRoot + 'llm/_/starred')).uuid;
  await expand.click();
  await first.click();
  await expect(first).toHaveAttribute('aria-pressed', 'true');
  expect(await starred()).toBe(process.env.LANGBOT_DIALOG_MODEL);
  await second.click();
  await expect(first).toHaveAttribute('aria-pressed', 'false');
  expect(await starred()).toBe(process.env.LANGBOT_RETRY_MODEL);
  await page.reload();
  await expand.click();
  await expect(second).toHaveAttribute('aria-pressed', 'true');
  await second.click();
  await expect(second).toHaveAttribute('aria-pressed', 'false');
  expect(await starred()).toBeNull();
});
