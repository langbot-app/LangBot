import { expect, test } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

const chat = {
  uuid: 'assistant-test',
  revision: 0,
  status: 'ready',
  messages: [],
  pending: [],
  error: null,
  model_uuid: null,
  model_name: null,
};

test('setup choices survive refresh and submit the selected options', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.addInitScript(() => {
    localStorage.setItem(
      'langbot-assistant:workspace-playwright:account-playwright',
      'assistant-test',
    );
  });
  const choice = {
    ...chat,
    revision: 1,
    status: 'choice',
    model_uuid: 'llm-valid',
    model_name: 'Assistant model',
    messages: [{ role: 'user', content: 'Build a QQ assistant' }],
    choice_plan: {
      summary: 'Create a QQ assistant with knowledge answers.',
      fields: [
        {
          key: 'bot',
          label: 'Bot',
          control: 'radio',
          selected: 'reuse',
          options: [
            { id: 'reuse', label: 'Reuse qq', description: 'Keep its routes.' },
            { id: 'new', label: 'Create new', description: 'Separate bot.' },
          ],
        },
        {
          key: 'model',
          label: 'Model',
          control: 'select',
          selected: 'model-one',
          options: [
            { id: 'model-one', label: 'Model one', description: '' },
            { id: 'model-two', label: 'Model two', description: '' },
          ],
        },
      ],
    },
  };
  let current: Record<string, unknown> = choice;
  let submitted: Record<string, unknown> | null = null;
  await page.route('**/api/v1/assistant/conversations', (route) =>
    route.fulfill({ json: { code: 0, data: { conversations: [] } } }),
  );
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test',
    (route) => route.fulfill({ json: { code: 0, data: current } }),
  );
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      submitted = route.request().postDataJSON();
      current = {
        ...choice,
        revision: 2,
        status: 'ready',
        choice_plan: null,
        messages: [
          { role: 'user', content: 'Build a QQ assistant' },
          { role: 'assistant', content: 'Continuing setup.' },
        ],
      };
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: current }) + '\n',
      });
    },
  );

  await page.setViewportSize({ width: 375, height: 667 });
  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  const ask = page.getByRole('button', { name: 'Ask assistant' });
  await ask.click();
  await expect(assistant.getByText('Setup plan')).toBeVisible();
  await page.reload();
  await ask.click();
  const plan = assistant.getByText('Setup plan').locator('..').locator('..');
  await expect(plan.getByRole('radio', { name: /Reuse qq/ })).toBeChecked();
  await plan.getByRole('radio', { name: /Create new/ }).check();
  await plan.getByRole('combobox').click();
  await page.getByRole('option', { name: 'Model two' }).click();
  const bounds = (await assistant.boundingBox())!;
  expect(bounds.x).toBeGreaterThanOrEqual(0);
  expect(bounds.x + bounds.width).toBeLessThanOrEqual(375);
  await plan.getByRole('button', { name: 'Continue setup' }).click();
  await expect(assistant.getByText('Continuing setup.')).toBeVisible();
  expect(submitted).toMatchObject({
    revision: 1,
    choices: { bot: 'new', model: 'model-two' },
  });
});

test('a conversation paused after repeated checks can continue', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.addInitScript(() => {
    localStorage.setItem(
      'langbot-assistant:workspace-playwright:account-playwright',
      'assistant-test',
    );
  });
  const stopped = {
    ...chat,
    revision: 1,
    status: 'failed',
    error: 'no_progress',
    model_uuid: 'llm-valid',
    model_name: 'Assistant model',
    messages: [{ role: 'user', content: 'Build a QQ assistant' }],
  };
  let current: Record<string, unknown> = stopped;
  let submitted: Record<string, unknown> | null = null;
  await page.route('**/api/v1/assistant/conversations', (route) =>
    route.fulfill({ json: { code: 0, data: { conversations: [] } } }),
  );
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test',
    (route) => route.fulfill({ json: { code: 0, data: current } }),
  );
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      submitted = route.request().postDataJSON();
      current = {
        ...stopped,
        revision: 2,
        status: 'ready',
        error: null,
        messages: [
          { role: 'user', content: 'Build a QQ assistant' },
          { role: 'assistant', content: 'Continuing from saved results.' },
        ],
      };
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: current }) + '\n',
      });
    },
  );

  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await expect(
    assistant.getByText(/paused after repeated checks/),
  ).toBeVisible();
  await assistant
    .getByRole('button', { name: 'Continue', exact: true })
    .click();
  await expect(
    assistant.getByText('Continuing from saved results.'),
  ).toBeVisible();
  expect(submitted).toMatchObject({ revision: 1, continue_run: true });
});

test('opens beside the application, is resized, and lies over it on small screens', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.route('**/api/v1/provider/providers', (route) =>
    route.fulfill({
      json: { code: 0, data: { providers: [{ uuid: 'provider' }] } },
    }),
  );
  await page.route('**/api/v1/assistant/recommended-model', (route) =>
    route.fulfill({
      json: { code: 0, data: { uuid: 'llm-valid', name: 'Model' } },
    }),
  );
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/home/bots');
  const panel = page.getByRole('dialog', { name: 'Workspace assistant' });
  const bar = page.locator('[data-slot="app-bar"]');
  const ask = bar.getByRole('button', { name: 'Ask assistant' });
  const surface = page.locator('[data-slot="app-surface"]');
  const sidebar = page.locator('[data-slot="sidebar"]');
  await ask.click();
  await expect(panel).toHaveCount(0);
  await expect(sidebar).toHaveAttribute('data-state', 'expanded');
  const whole = (await surface.boundingBox())!;
  expect(whole.x).toBe(0);
  expect(whole.width).toBe(1440 - 8);

  // The surface gives way; nothing of it is covered.
  await ask.click();
  await expect(panel.getByRole('textbox')).toBeFocused();
  await expect(ask).toHaveAttribute('aria-expanded', 'true');
  const beside = (await panel.boundingBox())!;
  const shrunk = (await surface.boundingBox())!;
  expect(beside.width).toBe(400);
  expect(shrunk.x + shrunk.width).toBeLessThanOrEqual(beside.x);
  expect(beside.x + beside.width).toBeLessThanOrEqual(1440);
  expect(beside.y + beside.height).toBeLessThanOrEqual(
    (await bar.boundingBox())!.y + 1,
  );
  // The sidebar makes room, can be opened anyway, and comes back by itself.
  await expect(sidebar).toHaveAttribute('data-state', 'collapsed');
  await page.getByRole('button', { name: 'Toggle Sidebar' }).first().click();
  await expect(sidebar).toHaveAttribute('data-state', 'expanded');
  expect(
    await page.evaluate(() => localStorage.getItem('sidebar_state')),
  ).toBeNull();
  await page.getByRole('button', { name: 'Toggle Sidebar' }).first().click();

  const handle = panel.getByRole('separator', {
    name: 'Resize assistant width',
  });
  const grip = (await handle.boundingBox())!;
  await page.mouse.move(grip.x + 4, 400);
  await page.mouse.down();
  await page.mouse.move(grip.x + 4 - 120, 400, { steps: 8 });
  await page.mouse.up();
  await expect
    .poll(async () => (await panel.boundingBox())!.width)
    .toBeCloseTo(520, 0);
  await page.reload();
  await expect
    .poll(async () => (await panel.boundingBox())!.width)
    .toBeCloseTo(520, 0);
  await handle.focus();
  await page.keyboard.press('Home');
  await expect.poll(async () => (await panel.boundingBox())!.width).toBe(320);
  await page.keyboard.press('ArrowLeft');
  await expect.poll(async () => (await panel.boundingBox())!.width).toBe(344);

  await panel
    .getByRole('button', { name: 'Collapse workspace assistant', exact: true })
    .click();
  await expect(panel).toHaveCount(0);
  await expect(ask).toBeFocused();
  await expect(sidebar).toHaveAttribute('data-state', 'expanded');
  expect((await surface.boundingBox())!.width).toBe(whole.width);

  // On a phone it lies over the page and above the bar, and starts closed.
  await page.setViewportSize({ width: 375, height: 667 });
  await ask.click();
  const over = (await panel.boundingBox())!;
  expect(over.x).toBe(0);
  expect(over.width).toBe(375);
  expect(over.y + over.height).toBeLessThanOrEqual(
    (await bar.boundingBox())!.y + 1,
  );
  await expect(handle).toBeHidden();
  await expect(panel.getByRole('textbox')).toBeInViewport();
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(375);
  await page.reload();
  await expect(ask).toBeVisible();
  await expect(panel).toHaveCount(0);
});

test('work in progress is shown in the bar at the bottom', async ({ page }) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const item = {
    source: 'execution',
    id: 'run-1',
    event_id: 'run-1',
    status: 'running',
    status_group: 'running',
    title: 'message.received',
    event_type: 'message.received',
    target_kind: 'agent',
    target_id: 'agent-1',
    target_name: 'Support',
    bot_id: 'bot-1',
    bot_name: 'Website bot',
    created_at_ms: 1,
    progress_event: 'tool.started',
  };
  await page.route('**/api/v1/monitoring/in-flight/stream', (route) =>
    route.fulfill({
      contentType: 'text/event-stream',
      body: `data: ${JSON.stringify({
        kind: 'snapshot',
        data: { items: [item], active_total: 1, truncated: false },
      })}\n\n`,
    }),
  );
  await page.goto('/home/bots');
  const bar = page.locator('[data-slot="app-bar"]');
  const status = bar.getByRole('button', { name: 'In flight: 1' });
  await expect(status).toContainText('Calling a tool', { timeout: 20_000 });
  await status.click();
  const list = page.getByRole('dialog', { name: 'In flight' });
  await expect(list.getByText('Website bot')).toBeVisible();
  await expect(list.getByText('Support')).toBeVisible();
  const barTop = (await bar.boundingBox())!.y;
  await expect
    .poll(async () => {
      const box = (await list.boundingBox())!;
      return box.y + box.height;
    })
    .toBeLessThanOrEqual(barTop);
  await page.keyboard.press('Escape');
  await expect(list).toBeHidden();
});

test('sending survives model labels appearing and disappearing in stream snapshots', async ({
  page,
}) => {
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('console', (message) => {
    if (/createPortal|removeChild|createRoot/.test(message.text()))
      errors.push(message.text());
  });
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.route('**/api/v1/provider/providers', (route) =>
    route.fulfill({
      json: { code: 0, data: { providers: [{ uuid: 'provider' }] } },
    }),
  );
  await page.route('**/api/v1/assistant/recommended-model', (route) =>
    route.fulfill({
      json: { code: 0, data: { uuid: 'llm-valid', name: 'Recommended model' } },
    }),
  );
  let current: Record<string, unknown> = chat;
  await page.route('**/api/v1/assistant/conversations', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data:
          route.request().method() === 'POST' ? chat : { conversations: [] },
      },
    }),
  );
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test',
    (route) =>
      route.fulfill({
        json: { code: 0, data: current },
      }),
  );
  let turn = 0;
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    async (route) => {
      turn += 1;
      current = {
        ...chat,
        revision: turn,
        model_uuid: 'llm-valid',
        model_name: turn === 2 ? 'Snapshot model' : null,
        messages: [{ role: 'assistant', content: `Reply ${turn}` }],
      };
      await route.fulfill({
        contentType: 'application/x-ndjson',
        body:
          JSON.stringify({ kind: 'snapshot', data: current }) +
          '\n' +
          JSON.stringify({ kind: 'completed', data: current }) +
          '\n',
      });
    },
  );
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await expect(assistant).toBeVisible();
  const model = assistant.getByRole('combobox', { name: 'Select Model' });
  await expect(model).toContainText('Valid Mock Model');
  for (let i = 1; i <= 3; i++) {
    await assistant.getByRole('textbox').fill(`Hello ${i}`);
    await assistant.getByRole('button', { name: 'Send', exact: true }).click();
    await expect(
      assistant.getByText(`Reply ${i}`, { exact: true }),
    ).toBeVisible();
    await expect(model).toContainText('Valid Mock Model');
  }
  expect(errors).toEqual([]);
});

test('selects the available local model on entry and submits the visible model', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.route('**/api/v1/provider/providers', (route) =>
    route.fulfill({
      json: { code: 0, data: { providers: [{ uuid: 'provider' }] } },
    }),
  );
  await page.route('**/api/v1/assistant/recommended-model', (route) =>
    route.fulfill({
      json: { code: 0, data: { uuid: 'llm-valid', name: 'Recommended model' } },
    }),
  );
  await page.route('**/api/v1/assistant/conversations', (route) =>
    route.fulfill({ json: { code: 0, data: chat } }),
  );
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    async (route) => {
      expect(route.request().postDataJSON().model_uuid).toBe('llm-valid');
      const result = {
        ...chat,
        revision: 1,
        model_uuid: 'llm-valid',
        model_name: 'Recommended model',
        messages: [
          { role: 'user', content: 'Hello' },
          { role: 'assistant', content: 'Hello back' },
        ],
      };
      await route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: result }) + '\n',
      });
    },
  );
  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await expect(
    assistant.getByRole('combobox', { name: 'Select Model' }),
  ).toContainText('Valid Mock Model');
  await assistant.getByRole('textbox').fill('Hello');
  await assistant.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(
    assistant.getByText('Hello back', { exact: true }),
  ).toBeVisible();
});

test('multiple attachments keep the visible prompt accessible and send it unchanged', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.route('**/api/v1/provider/providers', (route) =>
    route.fulfill({
      json: { code: 0, data: { providers: [{ uuid: 'provider' }] } },
    }),
  );
  await page.route('**/api/v1/assistant/recommended-model', (route) =>
    route.fulfill({
      json: { code: 0, data: { uuid: 'llm-valid', name: 'Recommended model' } },
    }),
  );
  await page.route('**/api/v1/assistant/conversations', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data:
          route.request().method() === 'POST' ? chat : { conversations: [] },
      },
    }),
  );
  let submitted: Record<string, unknown> | null = null;
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    async (route) => {
      submitted = route.request().postDataJSON();
      await route.fulfill({
        contentType: 'application/x-ndjson',
        body:
          JSON.stringify({
            kind: 'completed',
            data: {
              ...chat,
              revision: 1,
              model_uuid: 'llm-valid',
              model_name: 'Recommended model',
              messages: [
                {
                  role: 'user',
                  content: 'Compare these attachments carefully.',
                },
                { role: 'assistant', content: 'Mocked response' },
              ],
            },
          }) + '\n',
      });
    },
  );

  await page.setViewportSize({ width: 480, height: 520 });
  await page.goto('/home/bots');
  const askAssistant = page.getByRole('button', { name: 'Ask assistant' });
  await expect(askAssistant).toHaveAttribute('aria-expanded', 'false');
  await askAssistant.click();
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await expect(
    assistant.getByRole('combobox', { name: 'Select Model' }),
  ).toContainText('Valid Mock Model');
  await assistant.locator('input[type="file"]').setInputFiles([
    {
      name: 'one.json',
      mimeType: 'application/json',
      buffer: Buffer.from('{}'),
    },
    {
      name: 'two.yaml',
      mimeType: 'application/yaml',
      buffer: Buffer.from('a: 1'),
    },
    { name: 'three.txt', mimeType: 'text/plain', buffer: Buffer.from('three') },
    {
      name: 'four.png',
      mimeType: 'image/png',
      buffer: Buffer.from(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/X8sAAAAASUVORK5CYII=',
        'base64',
      ),
    },
    {
      name: 'unsupported.bin',
      mimeType: 'application/octet-stream',
      buffer: Buffer.from('unsupported'),
    },
    {
      name: 'five.webp',
      mimeType: 'application/octet-stream',
      buffer: Buffer.from('RIFF0000WEBP'),
    },
  ]);

  const textbox = assistant.getByRole('textbox');
  await expect(textbox).toHaveValue('Please inspect the attached file(s).');
  await textbox.fill('Compare these attachments carefully.');
  await expect(textbox).toHaveValue('Compare these attachments carefully.');
  const cards = assistant.getByTestId('assistant-attachment-card');
  await expect(cards).toHaveCount(5);
  const widths = await cards.evaluateAll((elements) =>
    elements.map((element) => element.getBoundingClientRect().width),
  );
  const heights = await cards.evaluateAll((elements) =>
    elements.map((element) => element.getBoundingClientRect().height),
  );
  expect(widths.every((width) => Math.abs(width - 144) < 0.5)).toBe(true);
  expect(Math.max(...widths) - Math.min(...widths)).toBeLessThan(0.5);
  expect(heights.every((height) => Math.abs(height - 24) < 0.5)).toBe(true);
  const previews = cards.locator('img');
  await expect(previews).toHaveCount(2);
  expect(
    await previews.evaluateAll((elements) =>
      elements.every((element) => getComputedStyle(element).width === '16px'),
    ),
  ).toBe(true);
  expect(
    await previews.evaluateAll((elements) =>
      elements.every((element) => getComputedStyle(element).height === '16px'),
    ),
  ).toBe(true);
  await expect(cards.locator('img').nth(1)).toHaveAttribute(
    'src',
    /^data:image\/webp;base64,/,
  );
  const listOverflow = await cards
    .first()
    .evaluate((element) => getComputedStyle(element.parentElement!).overflowY);
  expect(listOverflow).toBe('auto');
  const textBounds = await textbox.boundingBox();
  const dialogBounds = await assistant.boundingBox();
  expect(textBounds).not.toBeNull();
  expect(dialogBounds).not.toBeNull();
  expect(textBounds!.width).toBeGreaterThan(dialogBounds!.width * 0.75);
  expect(textBounds!.y + textBounds!.height).toBeLessThan(
    dialogBounds!.y + dialogBounds!.height,
  );
  await page.screenshot({
    path: 'test-results/workspace-assistant-multiple-attachments.png',
  });
  await assistant
    .getByRole('button', { name: 'Send', exact: true })
    .evaluate((button: HTMLButtonElement) => button.click());
  await expect(
    assistant.getByText('Compare these attachments carefully.', {
      exact: true,
    }),
  ).toBeVisible();
  await expect.poll(() => submitted, { timeout: 5000 }).not.toBeNull();
  expect(submitted).toMatchObject({
    text: 'Compare these attachments carefully.',
    attachments: [
      { name: 'one.json' },
      { name: 'two.yaml' },
      { name: 'three.txt' },
      { name: 'four.png' },
      { name: 'five.webp', mime_type: 'image/webp' },
    ],
  });
});

test('late recommendation cannot overwrite manual selection, including request payload', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.route('**/api/v1/provider/providers', (route) =>
    route.fulfill({
      json: { code: 0, data: { providers: [{ uuid: 'provider' }] } },
    }),
  );
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route('**/api/v1/assistant/recommended-model', async (route) => {
    await gate;
    await route.fulfill({
      json: {
        code: 0,
        data: { uuid: 'recommended-other', name: 'Other recommendation' },
      },
    });
  });
  await page.route('**/api/v1/assistant/conversations', (route) =>
    route.fulfill({ json: { code: 0, data: chat } }),
  );
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    async (route) => {
      expect(route.request().postDataJSON().model_uuid).toBe('llm-valid');
      await route.fulfill({
        contentType: 'application/x-ndjson',
        body:
          JSON.stringify({
            kind: 'completed',
            data: {
              ...chat,
              revision: 1,
              model_uuid: 'llm-valid',
              model_name: 'Valid Mock Model',
              messages: [{ role: 'assistant', content: 'Manual model used' }],
            },
          }) + '\n',
      });
    },
  );
  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await assistant.getByRole('combobox', { name: 'Select Model' }).click();
  await page.getByRole('option', { name: /Valid Mock Model/ }).click();
  release();
  await expect(assistant.getByText('Preparing assistant…')).toHaveCount(0);
  await expect(
    assistant.getByRole('combobox', { name: 'Select Model' }),
  ).toContainText('Valid Mock Model');
  await assistant.getByRole('textbox').fill('Hello');
  await assistant.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(
    assistant.getByText('Manual model used', { exact: true }),
  ).toBeVisible();
});

test('renders streaming text and tool progress before completion', async ({
  page,
}) => {
  const { createServer } = await import('node:http');
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const started = {
    ...chat,
    revision: 1,
    status: 'running',
    model_uuid: 'llm-valid',
    model_name: 'Recommended model',
    messages: [{ role: 'user', content: 'Inspect resources' }],
  };
  let currentConversation: Record<string, unknown> = started;
  const server = createServer(async (req, res) => {
    res.setHeader('Access-Control-Allow-Origin', req.headers.origin || '*');
    res.setHeader('Access-Control-Allow-Credentials', 'true');
    res.setHeader(
      'Access-Control-Allow-Headers',
      req.headers['access-control-request-headers'] || '*',
    );
    if (req.method === 'OPTIONS') {
      res.end();
      return;
    }
    res.writeHead(200, { 'Content-Type': 'application/x-ndjson' });
    const emit = (kind: string, data: unknown) =>
      res.write(JSON.stringify({ kind, data }) + '\n');
    emit('snapshot', started);
    emit('phase', { phase: 'thinking', round: 1 });
    emit('text', { text: 'Inspecting your resources' });
    emit('phase', {
      phase: 'tool',
      tool: { name: 'list_resources', arguments: { kind: 'models' } },
    });
    await gate;
    currentConversation = {
      ...started,
      status: 'ready',
      messages: [
        ...started.messages,
        {
          role: 'tool',
          content: '{}',
          tool: {
            name: 'list_resources',
            arguments: { kind: 'models' },
            result: { total: 1, items: [] },
          },
        },
        { role: 'assistant', content: 'Found your model' },
      ],
    };
    emit('completed', currentConversation);
    res.end();
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const address = server.address() as { port: number };
  try {
    await installLangBotApiMocks(page, {
      authenticated: true,
      withAssistant: true,
    });
    // The panel refreshes the persisted conversation after streaming finishes.
    // Return the same snapshot as the stream instead of the generic API fallback.
    await page.route(
      '**/api/v1/assistant/conversations/assistant-test',
      (route) =>
        route.fulfill({ json: { code: 0, data: currentConversation } }),
    );
    await page.route('**/api/v1/provider/providers', (route) =>
      route.fulfill({
        json: { code: 0, data: { providers: [{ uuid: 'provider' }] } },
      }),
    );
    await page.route('**/api/v1/assistant/recommended-model', (route) =>
      route.fulfill({
        json: {
          code: 0,
          data: { uuid: 'llm-valid', name: 'Recommended model' },
        },
      }),
    );
    await page.route('**/api/v1/assistant/conversations', (route) =>
      route.fulfill({ json: { code: 0, data: chat } }),
    );
    await page.route(
      '**/api/v1/assistant/conversations/*/turn/stream',
      (route) =>
        route.continue({ url: `http://127.0.0.1:${address.port}/stream` }),
    );
    await page.goto('/home/bots');
    const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
    await expect(
      assistant.getByRole('combobox', { name: 'Select Model' }),
    ).toContainText('Valid Mock Model');
    await assistant.getByRole('textbox').fill('Inspect resources');
    await assistant.getByRole('button', { name: 'Send', exact: true }).click();
    await expect(
      assistant.getByText('Inspecting your resources', { exact: true }),
    ).toBeVisible();
    await expect(assistant.getByText('Find chat models')).toBeVisible();
    await expect(
      assistant.getByRole('button', { name: 'Stop task', exact: true }),
    ).toBeEnabled();
    release();
    await expect(
      assistant.getByText('Found your model', { exact: true }),
    ).toBeVisible();
    await expect(
      assistant.getByText('Inspecting your resources', { exact: true }),
    ).toHaveCount(0);
    const bubble = assistant
      .locator('[class*="assistantMessage"]')
      .filter({ hasText: 'Found your model' });
    // How it got there is folded away until asked for.
    const step = bubble.getByRole('button', {
      name: /Find chat models Completed/,
    });
    await expect(step).toHaveCount(0);
    await bubble.getByRole('button', { name: 'Steps (1)' }).click();
    await expect(step).toBeVisible();
  } finally {
    release();
    server.closeAllConnections();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

test('without usable models shows setup only and rechecks after model settings close', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.route('**/api/v1/provider/requesters', (route) =>
    route.fulfill({ json: { code: 0, data: { requesters: [] } } }),
  );
  let configured = false;
  let recommendations = 0;
  await page.route('**/api/v1/provider/models/llm', (route) => {
    if (configured) return route.fallback();
    return route.fulfill({ json: { code: 0, data: { models: [] } } });
  });
  await page.route('**/api/v1/provider/providers', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          providers: configured
            ? [
                {
                  uuid: 'provider',
                  name: 'Custom provider',
                  requester: 'openai-chat-completions',
                  config: {},
                },
              ]
            : [],
        },
      },
    }),
  );
  await page.route('**/api/v1/assistant/recommended-model', (route) => {
    recommendations++;
    return route.fulfill({
      json: { code: 0, data: { uuid: 'llm-valid', name: 'Recommended model' } },
    });
  });
  await page.goto('/home/bots');
  const setup = page.getByRole('dialog', {
    name: 'Workspace assistant',
  });
  await expect(
    setup.getByRole('button', { name: 'Sign in to LangBot Account' }),
  ).toBeVisible();
  await expect(setup.getByRole('textbox')).toHaveCount(0);
  expect(recommendations).toBe(0);
  await setup.getByRole('button', { name: 'Configure models' }).click();
  await expect(
    page.getByRole('dialog', { name: 'Settings', exact: true }),
  ).toBeVisible();
  configured = true;
  await page.keyboard.press('Escape');
  await expect(
    page
      .getByRole('dialog', { name: 'Workspace assistant' })
      .getByRole('combobox', { name: 'Select Model' }),
  ).toContainText('Valid Mock Model');
});

test('setup login starts the existing LangBot Account authorization flow', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.route('**/api/v1/provider/providers', (route) =>
    route.fulfill({
      json: { code: 0, data: { providers: [] } },
    }),
  );
  await page.route('**/api/v1/provider/models/llm', (route) =>
    route.fulfill({ json: { code: 0, data: { models: [] } } }),
  );
  const authorizationUrl =
    'https://space.langbot.app/authorize?state=assistant-bind-state';
  await page.route('**/api/v1/user/space/bind-authorize-url?**', (route) =>
    route.fulfill({
      json: { code: 0, data: { authorize_url: authorizationUrl } },
    }),
  );
  await page.goto('/home/bots');
  const origin = new URL(page.url()).origin;
  const request = page.waitForRequest(
    (request) =>
      new URL(request.url()).pathname ===
      '/api/v1/user/space/bind-authorize-url',
  );
  await page
    .getByRole('dialog', { name: 'Workspace assistant' })
    .getByRole('button', { name: 'Sign in to LangBot Account' })
    .click();
  const authorization = await request;
  expect(authorization.method()).toBe('GET');
  expect(new URL(authorization.url()).searchParams.get('redirect_uri')).toBe(
    `${origin}/auth/space/callback?mode=bind`,
  );
  expect(authorization.headers()['authorization']).toBe(
    'Bearer playwright-token',
  );
  expect(authorization.headers()['x-workspace-id']).toBeUndefined();
  await expect(page).toHaveURL(
    `${authorizationUrl}&utm_source=local_webui&utm_medium=app&utm_campaign=signup&utm_content=assistant`,
  );
});

test('switches conversations, restores background progress after reload and stops only the selected task', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.route('**/api/v1/provider/providers', (route) =>
    route.fulfill({
      json: { code: 0, data: { providers: [{ uuid: 'provider' }] } },
    }),
  );
  await page.route('**/api/v1/assistant/recommended-model', (route) =>
    route.fulfill({
      json: { code: 0, data: { uuid: 'llm-valid', name: 'Recommended model' } },
    }),
  );
  const running = {
    ...chat,
    uuid: 'running-chat',
    revision: 3,
    status: 'running',
    model_uuid: 'llm-valid',
    model_name: 'Recommended model',
    messages: [{ role: 'user', content: 'Background request' }],
    progress: {
      text: 'Working in the background',
      phase: 'thinking',
      round: 2,
    },
  };
  const ready = {
    ...chat,
    uuid: 'ready-chat',
    model_uuid: 'llm-valid',
    model_name: 'Recommended model',
    messages: [{ role: 'assistant', content: 'Previous answer' }],
  };
  let stopped = false;
  await page.route('**/api/v1/assistant/conversations', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          conversations: [
            {
              uuid: running.uuid,
              title: 'Background request',
              status: stopped ? 'failed' : 'running',
            },
            {
              uuid: ready.uuid,
              title: 'Previous conversation',
              status: 'ready',
            },
          ],
        },
      },
    }),
  );
  await page.route('**/api/v1/assistant/conversations/*', (route) => {
    const data = route.request().url().endsWith('ready-chat')
      ? ready
      : stopped
        ? {
            ...running,
            status: 'failed',
            error: 'stopped',
            progress: undefined,
          }
        : running;
    return route.fulfill({ json: { code: 0, data } });
  });
  await page.route(
    '**/api/v1/assistant/conversations/running-chat/stop',
    (route) => {
      expect(route.request().postDataJSON()).toEqual({ revision: 3 });
      stopped = true;
      return route.fulfill({
        json: {
          code: 0,
          data: {
            ...running,
            status: 'failed',
            error: 'stopped',
            progress: undefined,
          },
        },
      });
    },
  );
  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await assistant
    .getByRole('combobox', { name: 'Conversations', exact: true })
    .click();
  await page
    .getByRole('option', { name: '◌ Background request', exact: true })
    .click();
  await expect(
    assistant.getByText('Working in the background', { exact: true }),
  ).toBeVisible();
  await assistant
    .getByRole('combobox', { name: 'Conversations', exact: true })
    .click();
  await page
    .getByRole('option', { name: 'Previous conversation', exact: true })
    .click();
  await expect(
    assistant.getByText('Previous answer', { exact: true }),
  ).toBeVisible();
  expect(stopped).toBe(false);
  await assistant
    .getByRole('combobox', { name: 'Conversations', exact: true })
    .click();
  await page
    .getByRole('option', { name: '◌ Background request', exact: true })
    .click();
  await page.reload();
  await expect(
    assistant.getByText('Working in the background', { exact: true }),
  ).toBeVisible();
  await assistant
    .getByRole('button', { name: 'Stop task', exact: true })
    .click();
  await expect(assistant.getByRole('alert')).toContainText('Stopped.');
  await expect(
    assistant.getByRole('button', { name: 'Stop task', exact: true }),
  ).toHaveCount(0);
  await assistant
    .getByRole('button', { name: 'New conversation', exact: true })
    .click();
  await expect(assistant.getByRole('textbox')).toBeEmpty();
});

test('keeps the reading position through background updates and resumes following at the bottom', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.route('**/api/v1/provider/providers', (route) =>
    route.fulfill({
      json: { code: 0, data: { providers: [{ uuid: 'provider' }] } },
    }),
  );
  await page.route('**/api/v1/assistant/recommended-model', (route) =>
    route.fulfill({
      json: { code: 0, data: { uuid: 'llm-valid', name: 'Model' } },
    }),
  );
  let updates = 0;
  await page.route('**/api/v1/assistant/conversations', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          conversations: [
            {
              uuid: 'scroll-chat',
              title: 'Long conversation',
              status: 'running',
            },
          ],
        },
      },
    }),
  );
  await page.route('**/api/v1/assistant/conversations/scroll-chat', (route) => {
    updates++;
    return route.fulfill({
      json: {
        code: 0,
        data: {
          ...chat,
          uuid: 'scroll-chat',
          status: 'running',
          model_uuid: 'llm-valid',
          model_name: 'Model',
          messages: [
            {
              role: 'assistant',
              content: Array.from(
                { length: 40 },
                (_, i) => `Paragraph ${i}`,
              ).join('\n\n'),
            },
            { role: 'user', content: 'Go on' },
          ],
          progress: {
            text: Array.from({ length: updates }, (_, i) => `Update ${i}`).join(
              '\n\n',
            ),
            phase: 'thinking',
          },
        },
      },
    });
  });
  await page.goto('/home/bots');
  const panel = page.getByRole('dialog', { name: 'Workspace assistant' });
  await panel
    .getByRole('combobox', { name: 'Conversations', exact: true })
    .click();
  await page
    .getByRole('option', { name: '◌ Long conversation', exact: true })
    .click();
  const messages = panel.locator('[aria-live="polite"]');
  const gap = () =>
    messages.evaluate((el) => el.scrollHeight - el.clientHeight - el.scrollTop);
  await expect.poll(gap).toBeLessThan(2);
  await messages.hover();
  await page.mouse.wheel(0, -600);
  await expect.poll(gap).toBeGreaterThan(200);
  const position = await messages.evaluate((el) => el.scrollTop);
  const previousUpdates = updates;
  await expect.poll(() => updates).toBeGreaterThan(previousUpdates + 1);
  await expect
    .poll(() => messages.evaluate((el) => el.scrollTop))
    .toBeCloseTo(position, 0);
  await messages.hover();
  await page.mouse.wheel(0, 10000);
  await expect.poll(gap).toBeLessThan(2);
  const beforeFollow = updates;
  await expect.poll(() => updates).toBeGreaterThan(beforeFollow + 1);
  await expect.poll(gap).toBeLessThan(2);
});

const CHAT_KEY = 'langbot-assistant:workspace-playwright:account-playwright';

/** One conversation whose state the test changes while the page shows it. */
async function showChat(
  page: import('@playwright/test').Page,
  initial: Record<string, unknown>,
  options: Parameters<typeof installLangBotApiMocks>[1] = {},
) {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
    ...options,
  });
  await page.addInitScript(
    ([key]) => localStorage.setItem(key, 'assistant-test'),
    [CHAT_KEY],
  );
  const state = {
    current: { ...chat, model_uuid: 'llm-valid', ...initial } as Record<
      string,
      unknown
    >,
    commands: [] as Record<string, unknown>[],
    views: [] as Record<string, unknown>[],
  };
  const json = (data: unknown) => ({ json: { code: 0, data } });
  await page.route('**/api/v1/assistant/conversations', (route) =>
    route.fulfill(json({ conversations: [] })),
  );
  await page.route('**/api/v1/assistant/recommended-model', (route) =>
    route.fulfill(json({ uuid: 'llm-valid', name: 'Model' })),
  );
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test',
    (route) => route.fulfill(json(state.current)),
  );
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test/view',
    (route) => {
      const body = route.request().postDataJSON();
      state.views.push(body);
      return route.fulfill(
        json({ commands: body.active ? state.commands.splice(0) : [] }),
      );
    },
  );
  return state;
}

const toolMessage = (
  name: string,
  args: Record<string, unknown>,
  result: unknown,
  write = false,
) => ({
  role: 'tool',
  content: '{}',
  tool: { name, arguments: args, result, write },
});

test('a message sent during a run is queued, and sent normally once it ended', async ({
  page,
}) => {
  const running = {
    revision: 1,
    status: 'running',
    messages: [{ role: 'user', content: 'Build it' }],
  };
  const state = await showChat(page, running);
  let over = false;
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test/steer',
    (route) => {
      if (over) {
        state.current = { ...state.current, status: 'ready', queued: [] };
        return route.fulfill({
          status: 409,
          json: { code: 'stale_turn', msg: 'stale_turn' },
        });
      }
      state.current = {
        ...state.current,
        queued: [route.request().postDataJSON().text],
      };
      return route.fulfill({ json: { code: 0, data: state.current } });
    },
  );
  let submitted: Record<string, unknown> | null = null;
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      submitted = route.request().postDataJSON();
      state.current = {
        ...state.current,
        revision: 2,
        status: 'ready',
        messages: [{ role: 'assistant', content: 'Second run' }],
      };
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: state.current }) + '\n',
      });
    },
  );
  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  const box = assistant.getByRole('textbox');
  await expect(
    assistant.getByRole('button', { name: 'Stop task', exact: true }),
  ).toBeVisible();
  await box.fill('Use QQ instead');
  await box.press('Enter');
  await expect(
    assistant.getByText('Use QQ instead', { exact: true }),
  ).toBeVisible();
  await expect(assistant.getByText('Read before the next step')).toBeVisible();
  await expect(box).toBeEmpty();
  expect(submitted).toBeNull();
  // The run takes it.
  state.current = {
    ...state.current,
    queued: [],
    messages: [
      ...running.messages,
      { role: 'user', content: 'Use QQ instead' },
    ],
  };
  await expect(assistant.getByText('Read before the next step')).toHaveCount(0);
  over = true;
  await box.fill('One more thing');
  await box.press('Enter');
  await expect(
    assistant.getByText('Second run', { exact: true }),
  ).toBeVisible();
  expect(submitted).toMatchObject({ revision: 1, text: 'One more thing' });
});

test('stopping follows a run that started meanwhile and shows that it ended', async ({
  page,
}) => {
  const state = await showChat(page, {
    revision: 1,
    status: 'running',
    messages: [{ role: 'user', content: 'Build it' }],
  });
  const revisions: number[] = [];
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test/stop',
    (route) => {
      const { revision } = route.request().postDataJSON();
      revisions.push(revision);
      if (revision !== 2) {
        state.current = { ...state.current, revision: 2 };
        return route.fulfill({
          status: 409,
          json: { code: 'stale_turn', msg: 'stale_turn' },
        });
      }
      state.current = { ...state.current, status: 'failed', error: 'stopped' };
      return route.fulfill({ json: { code: 0, data: state.current } });
    },
  );
  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await assistant
    .getByRole('button', { name: 'Stop task', exact: true })
    .click();
  await expect(assistant.getByRole('alert')).toContainText('Stopped.');
  await expect(
    assistant.getByRole('button', { name: 'Stop task', exact: true }),
  ).toHaveCount(0);
  expect(revisions).toEqual([1, 2]);
  // The conversation goes on.
  await assistant.getByRole('textbox').fill('Continue');
  await expect(
    assistant.getByRole('button', { name: 'Send', exact: true }),
  ).toBeEnabled();
});

test('opens pages only while showing the conversation, and never over unsaved edits', async ({
  page,
}) => {
  const state = await showChat(page, {
    messages: [{ role: 'assistant', content: 'Hello' }],
  });
  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await expect(assistant.getByText('Hello', { exact: true })).toBeVisible();
  await page.evaluate(() => Object.assign(window, { notReloaded: true }));
  state.commands.push({ id: 'c1', path: '/home/knowledge' });
  await expect(page).toHaveURL(/\/home\/knowledge$/);
  expect(await page.evaluate(() => 'notReloaded' in window)).toBe(true);
  await expect
    .poll(() => state.views.flatMap((view) => view.done as unknown[]))
    .toEqual([{ id: 'c1', opened: true }]);

  // Settings open over the page.
  state.commands.push({
    id: 'c2',
    path: '/home/monitoring?action=showModelSettings',
    action: 'showModelSettings',
  });
  await expect(page).toHaveURL(/\/home\/knowledge\?action=showModelSettings$/);
  await page.keyboard.press('Escape');

  // A page being filled in stays.
  await page.goto('/home/knowledge?id=new');
  await expect(assistant.getByText('Hello', { exact: true })).toBeVisible();
  state.commands.push({ id: 'c3', path: '/home/bots' });
  await expect
    .poll(() => state.views.flatMap((view) => view.done as unknown[]))
    .toContainEqual({ id: 'c3', opened: false, reason: 'unsaved_changes' });
  await expect(page).toHaveURL(/\/home\/knowledge\?id=new$/);
  state.current = {
    ...state.current,
    messages: [
      { role: 'user', content: 'Show the bot' },
      toolMessage(
        'open_page',
        { page: 'bot', id: 'b' },
        {
          opened: false,
          reason: 'unsaved_changes',
          url: '/home/bots?id=b',
          name: 'QQ bot',
        },
      ),
      { role: 'assistant', content: 'It is ready' },
    ],
  };
  await expect(assistant.getByText(/unsaved changes/)).toBeVisible();

  // Collapsed, it shows nothing and is not asked.
  await assistant
    .getByRole('button', { name: 'Collapse workspace assistant', exact: true })
    .click();
  await expect.poll(() => state.views.at(-1)?.active).toBe(false);
  const reports = state.views.length;
  state.commands.push({ id: 'c4', path: '/home/bots' });
  await page.waitForTimeout(3000);
  expect(state.views.length).toBe(reports);
  await expect(page).toHaveURL(/\/home\/knowledge\?id=new$/);
  state.commands.length = 0;
  await page
    .getByRole('button', { name: 'Ask assistant', exact: true })
    .click();
  // The user may go there anyway.
  await assistant.getByRole('button', { name: 'Open “QQ bot”' }).click();
  await expect(page).toHaveURL(/\/home\/bots\?id=b$/);
});

test('lists in the sidebar follow what the assistant changes', async ({
  page,
}) => {
  const state = await showChat(page, {
    status: 'running',
    revision: 1,
    messages: [{ role: 'user', content: 'Build it' }],
  });
  let workflows: Record<string, unknown>[] = [];
  await page.route('**/api/v1/workflows', (route) =>
    route.fulfill({ json: { code: 0, data: { workflows } } }),
  );
  // Wide enough for the sidebar beside the assistant.
  await page.setViewportSize({ width: 1680, height: 900 });
  await page.goto('/home/workflows');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await expect(assistant.getByText('Build it', { exact: true })).toBeVisible();
  const entry = page
    .locator('[data-slot="sidebar"]')
    .getByRole('link', { name: /Group welcome/ });
  await expect(entry).toHaveCount(0);
  workflows = [
    { uuid: 'wf-1', name: 'Group welcome', emoji: '👋', kind: 'workflow' },
  ];
  const created = toolMessage(
    'save_workflow',
    { name: 'Group welcome' },
    { uuid: 'wf-1', name: 'Group welcome' },
    true,
  );
  state.current = {
    ...state.current,
    messages: [{ role: 'user', content: 'Build it' }, created],
  };
  await expect(entry).toBeVisible();
  workflows = [];
  state.current = {
    ...state.current,
    messages: [
      { role: 'user', content: 'Build it' },
      created,
      toolMessage(
        'workspace_call',
        {
          operation_id: 'workflow.delete',
          arguments: { workflow_uuid: 'wf-1' },
        },
        { ok: true },
        true,
      ),
    ],
  };
  await expect(entry).toHaveCount(0);
});

test('the chosen model stays chosen until it is gone', async ({ page }) => {
  await showChat(page, { model_uuid: 'llm-valid' });
  const names = [
    ['llm-valid', 'First model'],
    ['llm-other', 'Second model'],
  ];
  let offered = names;
  await page.route('**/api/v1/provider/models/llm*', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          models: offered.map(([uuid, name]) => ({
            uuid,
            name,
            abilities: ['func_call'],
            provider: { uuid: 'p', name: 'Provider', requester: 'openai' },
          })),
        },
      },
    }),
  );
  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  const model = assistant.getByRole('combobox', { name: 'Select Model' });
  await expect(model).toContainText('First model');
  // Wide enough for a model's name: the label is not cut off.
  expect(
    await model.evaluate((el) => {
      const label = el.querySelector('[data-model-name]')!;
      return label.scrollWidth <= label.clientWidth;
    }),
  ).toBe(true);
  await model.click();
  await page.getByRole('option', { name: /Second model/ }).click();
  await expect(model).toContainText('Second model');
  await page.reload();
  await expect(model).toContainText('Second model');
  await assistant
    .getByRole('button', { name: 'New conversation', exact: true })
    .click();
  await expect(model).toContainText('Second model');
  offered = names.slice(0, 1);
  await page.reload();
  await expect(model).toContainText('First model');
  offered = names;
  await page.reload();
  await expect(model).toContainText('Second model');
});

test('the open page goes along with a message, and a draft grows on the canvas', async ({
  page,
}) => {
  const { createServer } = await import('node:http');
  const state = await showChat(page, {
    messages: [{ role: 'assistant', content: 'Hello' }],
  });
  const step = (id: string, type: string, config: object) => ({
    id,
    type,
    name: id,
    config,
  });
  const stored = {
    uuid: 'wf-1',
    name: 'Customer flow',
    emoji: '🧭',
    timezone: 'UTC',
    graph: {
      nodes: [
        {
          ...step('start', 'start', { type: 'message' }),
          position: { x: 0, y: 0 },
        },
      ],
      edges: [],
    },
  };
  await page.route('**/api/v1/workflows/wf-1', (route) =>
    route.fulfill({
      json: { code: 0, data: { workflow: stored, issues: [] } },
    }),
  );
  await page.route('**/api/v1/workflows/_/node-types', (route) =>
    route.fulfill({ json: { code: 0, data: { node_types: [] } } }),
  );
  const gates: (() => void)[] = [];
  const gate = () => new Promise<void>((resolve) => gates.push(resolve));
  const next = async () => {
    await expect.poll(() => gates.length).toBeGreaterThan(0);
    gates.shift()!();
  };
  const server = createServer(async (req, res) => {
    res.setHeader('Access-Control-Allow-Origin', req.headers.origin || '*');
    res.setHeader('Access-Control-Allow-Credentials', 'true');
    res.setHeader(
      'Access-Control-Allow-Headers',
      req.headers['access-control-request-headers'] || '*',
    );
    if (req.method === 'OPTIONS') return void res.end();
    res.writeHead(200, { 'Content-Type': 'application/x-ndjson' });
    const emit = (kind: string, data: unknown) =>
      res.write(JSON.stringify({ kind, data }) + '\n');
    const running = { ...state.current, status: 'running', revision: 1 };
    emit('snapshot', running);
    emit('draft', {
      id: 'c1',
      version: 1,
      done: false,
      workflow_uuid: 'wf-1',
      edges: [
        { from: 'start', to: 'ask' },
        { from: 'ask', to: 'thanks' },
      ],
      nodes: [],
      writing: step('ask', 'llm', { prompt: 'Summar' }),
    });
    await gate();
    emit('draft', {
      id: 'c1',
      version: 2,
      done: false,
      nodes: [step('ask', 'llm', { prompt: 'Summarize' })],
      writing: step('thanks', 'reply', { text: 'Tha' }),
    });
    await gate();
    emit('draft', {
      id: 'c1',
      version: 3,
      done: true,
      nodes: [step('thanks', 'reply', { text: 'Thanks {{ ask.text }}' })],
      writing: null,
    });
    await gate();
    state.current = {
      ...running,
      status: 'failed',
      error: 'stopped',
    };
    emit('completed', state.current);
    res.end();
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address() as { port: number };
  let sent: Record<string, unknown> = {};
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      sent = route.request().postDataJSON();
      return route.continue({ url: `http://127.0.0.1:${port}/stream` });
    },
  );
  try {
    await page.goto('/home/workflows?id=wf-1');
    const assistant = page.getByRole('dialog', {
      name: 'Workspace assistant',
    });
    await expect(page.getByTestId('step-start')).toBeVisible({
      timeout: 20_000,
    });
    await expect(assistant.getByTestId('assistant-page')).toContainText(
      'Customer flow',
    );
    await assistant.getByRole('textbox').fill('Add a summary');
    await assistant.getByRole('textbox').press('Enter');
    const banner = page.getByTestId('workflow-draft');
    await expect(banner).toContainText('Building');
    // Nobody can interfere while it is written.
    const overlay = page.getByTestId('assistant-overlay');
    await expect(overlay).toHaveAttribute('data-active', 'true');
    await expect(page.getByTestId('start-bar')).toBeHidden();
    const canvas = (await page.getByTestId('workflow-canvas').boundingBox())!;
    const veil = (await overlay.boundingBox())!;
    expect(veil.width).toBeGreaterThanOrEqual(canvas.width);
    expect(veil.height).toBeGreaterThanOrEqual(canvas.height);
    const still = await page.locator('.react-flow__viewport').boundingBox();
    expect(
      await page
        .getByTestId('step-ask')
        .click({ timeout: 800 })
        .then(
          () => 'clicked',
          () => 'blocked',
        ),
    ).toBe('blocked');
    expect(still).not.toBeNull();
    await expect(page.getByTestId('step-ask')).toBeVisible();
    await expect(page.getByTestId('step-thanks')).toHaveCount(0);
    expect(sent.page).toEqual({ page: 'processor', id: 'wf-1' });
    await next();
    await expect(page.getByTestId('step-thanks')).toBeVisible();
    await next();
    await expect(banner).toContainText('Working');
    await expect(page.getByTestId('step-thanks')).toContainText('Thanks');
    // It is only shown: there is nothing to save.
    await expect(page.getByRole('button', { name: 'Save' })).toBeDisabled();
    await next();
    // Nothing came of it: the workflow is as it was.
    await expect(banner).toHaveCount(0);
    await expect(overlay).toHaveCount(0);
    await expect(page.getByTestId('start-bar')).toBeVisible();
    await expect(page.getByTestId('step-ask')).toHaveCount(0);
    await expect(page.getByTestId('step-start')).toBeVisible();

    await assistant
      .getByRole('button', { name: 'Leave this page out' })
      .click();
    await expect(assistant.getByTestId('assistant-page')).toHaveCount(0);
  } finally {
    gates.forEach((resolve) => resolve());
    server.closeAllConnections();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

test('what the assistant built is shown whole, and stopping always frees the canvas', async ({
  page,
}) => {
  const step = (id: string, type: string, config: object, y = 0) => ({
    id,
    type,
    name: id,
    config,
    position: { x: 0, y },
  });
  const start = step('start', 'start', { type: 'message' });
  const built = [
    start,
    ...Array.from({ length: 7 }, (_, i) =>
      step(`say${i}`, 'reply', { text: `Hello ${i}` }, 190 * (i + 1)),
    ),
  ];
  const edges = built
    .slice(1)
    .map((node, i) => ({ from: built[i].id, to: node.id }));
  const stored = {
    uuid: 'wf-1',
    name: 'Customer flow',
    emoji: '🧭',
    timezone: 'UTC',
    graph: { nodes: [start], edges: [] as object[] },
  };
  const saving = {
    role: 'assistant',
    content: '',
    tool_calls: [
      {
        id: 'save-1',
        type: 'function',
        function: { name: 'save_workflow', arguments: '{}' },
      },
    ],
  };
  const state = await showChat(page, {
    status: 'running',
    revision: 1,
    messages: [{ role: 'user', content: 'Build it' }],
    draft: {
      id: 'c1',
      version: 1,
      done: false,
      workflow_uuid: 'wf-1',
      edges,
      nodes: built.slice(1, 4),
      writing: built[4],
    },
  });
  await page.route('**/api/v1/workflows/_/node-types', (route) =>
    route.fulfill({ json: { code: 0, data: { node_types: [] } } }),
  );
  await page.route('**/api/v1/workflows/wf-1', (route) =>
    route.fulfill({
      json: { code: 0, data: { workflow: stored, issues: [] } },
    }),
  );
  let stops = 0;
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test/stop',
    (route) => {
      stops += 1;
      return route.abort();
    },
  );
  await page.goto('/home/workflows?id=wf-1');
  const overlay = page.getByTestId('assistant-overlay');
  await expect(overlay).toHaveAttribute('data-active', 'true', {
    timeout: 20_000,
  });
  await expect(page.getByRole('button', { name: 'Save' })).toBeDisabled();

  // Waiting to be confirmed: free to look around, all of it in view.
  state.current = {
    ...state.current,
    status: 'approval',
    revision: 2,
    draft: null,
    pending: [
      {
        name: 'save_workflow',
        arguments: { workflow_uuid: 'wf-1', nodes: built, edges },
      },
    ],
  };
  await expect(overlay).toHaveCount(0);
  await expect(page.getByTestId('workflow-draft')).toContainText('Draft');
  const inView = async () => {
    const canvas = (await page.getByTestId('workflow-canvas').boundingBox())!;
    const first = (await page.getByTestId('step-start').boundingBox())!;
    const last = (await page.getByTestId('step-say6').boundingBox())!;
    return (
      first.y >= canvas.y && last.y + last.height <= canvas.y + canvas.height
    );
  };
  await expect.poll(inView).toBe(true);

  // Saved: the same again with what is stored now, and no pane in the way.
  stored.graph = {
    nodes: built,
    edges: edges.map((edge, i) => ({ id: `e${i}`, ...edge })),
  };
  state.current = {
    ...state.current,
    status: 'ready',
    revision: 3,
    pending: [],
    messages: [
      { role: 'user', content: 'Build it' },
      saving,
      toolMessage(
        'save_workflow',
        { workflow_uuid: 'wf-1' },
        { uuid: 'wf-1', name: 'Customer flow' },
        true,
      ),
      { role: 'assistant', content: 'Saved' },
    ],
  };
  await expect(page.getByTestId('workflow-draft')).toHaveCount(0);
  await expect(page.getByTestId('step-say6')).toBeVisible();
  await expect.poll(inView).toBe(true);
  expect(stops).toBe(0);
});

test('the canvas is free again even when stopping fails', async ({ page }) => {
  await showChat(page, {
    status: 'running',
    revision: 1,
    messages: [{ role: 'user', content: 'Build it' }],
    draft: {
      id: 'c1',
      version: 1,
      done: false,
      workflow_uuid: 'wf-1',
      nodes: [],
      writing: {
        id: 'ask',
        type: 'llm',
        name: 'ask',
        config: { prompt: 'Summar' },
      },
    },
  });
  await page.route('**/api/v1/workflows/_/node-types', (route) =>
    route.fulfill({ json: { code: 0, data: { node_types: [] } } }),
  );
  await page.route('**/api/v1/workflows/wf-1', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          workflow: {
            uuid: 'wf-1',
            name: 'Customer flow',
            timezone: 'UTC',
            graph: {
              nodes: [
                {
                  id: 'start',
                  type: 'start',
                  name: 'start',
                  config: { type: 'message' },
                  position: { x: 0, y: 0 },
                },
              ],
              edges: [],
            },
          },
          issues: [],
        },
      },
    }),
  );
  let stops = 0;
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test/stop',
    (route) => {
      stops += 1;
      return route.abort();
    },
  );
  await page.goto('/home/workflows?id=wf-1');
  const overlay = page.getByTestId('assistant-overlay');
  await expect(overlay).toBeVisible({ timeout: 20_000 });
  await overlay.getByRole('button', { name: 'Stop' }).click();
  await expect(overlay).toHaveCount(0);
  await expect.poll(() => stops).toBeGreaterThan(0);
  await page.getByRole('button', { name: 'Start blank' }).click();
  await page.getByTestId('step-start').click({ position: { x: 60, y: 12 } });
  await expect(page.getByTestId('step-panel')).toBeVisible();
});

const SANDBOX = {
  state: 'ready',
  backend: 'docker',
  enabled: true,
  network: true,
  exists: true,
  awake: false,
  running: false,
  size_bytes: 157286400,
  quota_bytes: 2147483648,
};

test('the sandbox shows its state, is managed and says why it cannot be used', async ({
  page,
}) => {
  const entry = makeWorkspaceEntry(
    'workspace-playwright',
    'Playwright',
    'local',
  );
  entry.permissions = [...entry.permissions, 'workspace.update'];
  await showChat(page, {}, { workspaces: [entry] });
  let sandbox: Record<string, unknown> = { ...SANDBOX };
  const sent: unknown[] = [];
  await page.route('**/api/v1/assistant/sandbox', (route) => {
    if (route.request().method() === 'PUT') {
      sent.push(route.request().postDataJSON());
      sandbox = { ...sandbox, ...route.request().postDataJSON() };
    }
    return route.fulfill({ json: { code: 0, data: sandbox } });
  });
  let resets = 0;
  await page.route('**/api/v1/assistant/sandbox/reset', (route) => {
    resets += 1;
    sandbox = { ...sandbox, exists: false, size_bytes: undefined };
    return route.fulfill({ json: { code: 0, data: sandbox } });
  });
  await page.goto('/home/bots');
  const open = page.getByRole('button', { name: 'Assistant sandbox' });
  await open.click();
  const panel = page.getByRole('dialog', { name: 'Assistant sandbox' });
  await expect(panel.getByRole('status')).toHaveText('Asleep');
  await expect(panel).toContainText('150.0 MB / 2.0 GB · docker');
  await panel.getByRole('switch', { name: 'Network access' }).click();
  await expect.poll(() => sent).toEqual([{ network: false }]);

  // Deleting everything is asked about first.
  await panel.getByRole('button', { name: 'Empty the sandbox' }).click();
  const confirm = page.getByRole('alertdialog');
  await expect(confirm).toContainText('cannot be undone');
  expect(resets).toBe(0);
  await confirm.getByRole('button', { name: 'Empty the sandbox' }).click();
  await expect.poll(() => resets).toBe(1);

  for (const [state, label, reason] of [
    ['disabled', 'Not enabled', 'box.enabled'],
    ['unsafe', 'Not isolated', 'Docker or nsjail'],
    ['unreachable', 'Unreachable', 'Box is running'],
    ['something_new', '', 'Box is running'],
  ]) {
    sandbox = { ...SANDBOX, state };
    await page.keyboard.press('Escape');
    await expect(panel).toBeHidden();
    await open.click();
    await expect(panel).toContainText(reason);
    if (label) await expect(panel.getByRole('status')).toHaveText(label);
    await expect(panel.getByRole('switch')).toHaveCount(0);
  }
});

test('Cloud keeps assistant files for a while and they can be emptied', async ({
  page,
}) => {
  const entry = makeWorkspaceEntry(
    'workspace-playwright',
    'Playwright',
    'local',
  );
  entry.permissions = [...entry.permissions, 'workspace.update'];
  await showChat(page, {}, { workspaces: [entry] });
  let sandbox: Record<string, unknown> = {
    state: 'ready',
    backend: 'opensandbox',
    enabled: true,
    network: false,
    ephemeral: true,
    effective_network: false,
    persistent_files: true,
    retention_sec: 3600,
    exists: true,
    size_bytes: 1048576,
    quota_bytes: 4294967296,
    workspace_disk_reserved_bytes: 8589934592,
    workspace_disk_limit_bytes: 42949672960,
  };
  let resets = 0;
  await page.route('**/api/v1/assistant/sandbox', (route) =>
    route.fulfill({ json: { code: 0, data: sandbox } }),
  );
  await page.route('**/api/v1/assistant/sandbox/reset', (route) => {
    resets += 1;
    sandbox = { ...sandbox, exists: false, size_bytes: 0 };
    return route.fulfill({ json: { code: 0, data: sandbox } });
  });
  await page.goto('/home/bots');
  await page.getByRole('button', { name: 'Assistant sandbox' }).click();
  const panel = page.getByRole('dialog', { name: 'Assistant sandbox' });
  await expect(panel).toContainText('kept for 1 h after the last use');
  await expect(panel).toContainText('1.0 MB / 4.0 GB · opensandbox');
  await expect(panel).toContainText('8.0 GB / 40.0 GB reserved');
  await expect(panel.getByRole('status')).toHaveText('Ready');
  await panel.getByRole('button', { name: 'Empty the sandbox' }).click();
  await page
    .getByRole('alertdialog')
    .getByRole('button', { name: 'Empty the sandbox' })
    .click();
  await expect.poll(() => resets).toBe(1);
  if (!(await panel.isVisible()))
    await page.getByRole('button', { name: 'Assistant sandbox' }).click();
  await expect(panel.getByRole('status')).toHaveText('Not used yet');
  await expect(
    panel.getByRole('button', { name: 'Empty the sandbox' }),
  ).toHaveCount(0);
});

test('files handed over can be downloaded from the answer', async ({
  page,
}) => {
  await showChat(page, {
    messages: [
      { role: 'user', content: 'Make a report' },
      toolMessage(
        'exec',
        { command: 'python3 report.py' },
        { ok: true, stdout: 'done', stderr: '' },
      ),
      toolMessage(
        'export_files',
        { paths: ['/workspace/projects/report.csv'] },
        {
          files: [
            {
              path: '/workspace/projects/report.csv',
              artifact_id: 'art_1',
              size: 3,
            },
          ],
        },
      ),
      { role: 'assistant', content: 'Here it is' },
    ],
  });
  await page.route('**/api/v1/artifacts/art_1/content', (route) =>
    route.fulfill({ contentType: 'text/csv', body: 'a,b' }),
  );
  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  const waiting = page.waitForEvent('download');
  await assistant.getByRole('button', { name: 'report.csv' }).click();
  expect((await waiting).suggestedFilename()).toBe('report.csv');
  await assistant.getByTestId('assistant-steps').click();
  await assistant.getByRole('button', { name: /Run a command/ }).click();
  await expect(assistant.getByText('$ python3 report.py')).toBeVisible();
});

test('the approval mode is chosen per conversation and switching never approves', async ({
  page,
}) => {
  const state = await showChat(page, {
    revision: 3,
    status: 'approval',
    approval_mode: 'pre_approval',
    messages: [
      { role: 'user', content: 'Clean up old bots' },
      {
        role: 'tool',
        content: '{}',
        tool: {
          name: 'workspace_call',
          arguments: { operation_id: 'bot.update' },
          result: { ok: true },
          write: true,
          auto_approved: true,
        },
      },
    ],
    pending: [
      {
        name: 'workspace_call',
        arguments: { operation_id: 'bot.delete', arguments: { uuid: 'b1' } },
        operation: {
          id: 'bot.delete',
          label: { en_US: 'Delete bot' },
          risk: 'dangerous',
        },
      },
    ],
  });
  const switched: Record<string, unknown>[] = [];
  let turn: Record<string, unknown> | null = null;
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test/approval-mode',
    (route) => {
      expect(route.request().method()).toBe('PATCH');
      const body = route.request().postDataJSON();
      switched.push(body);
      state.current = {
        ...state.current,
        revision: (state.current.revision as number) + 1,
        approval_mode: body.approval_mode,
      };
      return route.fulfill({ json: { code: 0, data: state.current } });
    },
  );
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      turn = route.request().postDataJSON();
      state.current = {
        ...state.current,
        revision: (state.current.revision as number) + 1,
        status: 'ready',
        pending: [],
      };
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: state.current }) + '\n',
      });
    },
  );

  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await assistant.getByTestId('assistant-steps').click();
  await expect(assistant.getByText('Auto-run')).toBeVisible();
  const mode = assistant.getByRole('button', { name: 'Approval mode' });
  await expect(mode).toHaveAttribute('data-mode', 'pre_approval');

  await mode.click();
  await expect(page.getByRole('menuitemradio', { checked: true })).toHaveText(
    /Pre-approval/,
  );
  await page.getByRole('menuitemradio', { name: /Checkpoint/ }).click();
  // The icon-only trigger still names the current mode.
  await expect(mode).toHaveAccessibleName('Approval mode: Checkpoint');
  await expect(mode).toHaveAttribute('data-mode', 'checkpoint');
  expect(switched).toEqual([{ revision: 3, approval_mode: 'checkpoint' }]);
  // The waiting batch is still waiting for its own answer.
  expect(turn).toBeNull();

  const confirm = assistant.getByRole('button', {
    name: 'Confirm and execute',
  });
  await expect(confirm).toBeDisabled();
  await assistant
    .getByLabel(/I understand this operation is dangerous/)
    .check();
  await confirm.click();
  await expect
    .poll(() => turn)
    .toMatchObject({
      revision: 4,
      approved: true,
      confirm_dangerous: true,
    });
});

test('a new conversation starts in the mode picked last; older servers keep it read-only', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.addInitScript(() => {
    localStorage.setItem(
      'langbot-assistant:workspace-playwright:account-playwright:approval-mode',
      'auto',
    );
  });
  let created: unknown = null;
  let turn: Record<string, unknown> | null = null;
  // An older server ignores the body and leaves approval_mode out.
  const legacy = {
    ...chat,
    model_uuid: 'llm-valid',
    model_name: 'Assistant model',
  };
  await page.route('**/api/v1/assistant/conversations', (route) => {
    if (route.request().method() === 'POST') {
      created = route.request().postDataJSON();
      return route.fulfill({ json: { code: 0, data: legacy } });
    }
    return route.fulfill({ json: { code: 0, data: { conversations: [] } } });
  });
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test',
    (route) => route.fulfill({ json: { code: 0, data: legacy } }),
  );
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      turn = route.request().postDataJSON();
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body:
          JSON.stringify({
            kind: 'completed',
            data: {
              ...legacy,
              revision: 1,
              messages: [
                { role: 'user', content: 'Hello' },
                { role: 'assistant', content: 'Hi there.' },
              ],
            },
          }) + '\n',
      });
    },
  );

  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  const mode = assistant.getByRole('button', { name: 'Approval mode' });
  await expect(mode).toHaveAttribute('data-mode', 'auto');
  await expect(mode).toBeEnabled();
  await assistant.getByRole('textbox').fill('Hello');
  await assistant.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(assistant.getByText('Hi there.')).toBeVisible();
  expect(created).toEqual({ approval_mode: 'auto' });
  expect(turn).not.toHaveProperty('approval_mode');
  await expect(mode).toBeDisabled();
});

test('a stale poll cannot erase a streamed reply, and the same revision can still progress', async ({
  page,
}) => {
  const state = await showChat(page, {});
  const completed = {
    ...state.current,
    revision: 1,
    messages: [
      { role: 'user', content: 'Hello' },
      { role: 'assistant', content: 'Saved reply' },
    ],
  };
  let streamed = false;
  let staleReads = 0;
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      streamed = true;
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: completed }) + '\n',
      });
    },
  );
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test',
    (route) => {
      if (streamed && state.current.revision === 0) {
        staleReads++;
        // An empty read must leave the last known reply intact as well.
        if (staleReads === 1)
          return route.fulfill({ json: { code: 0, data: {} } });
      }
      return route.fallback();
    },
  );
  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await assistant.getByRole('textbox').fill('Hello');
  await assistant.getByRole('button', { name: 'Send', exact: true }).click();
  // The next poll is scheduled only after the previous response was applied.
  await expect
    .poll(() => staleReads, { timeout: 10000 })
    .toBeGreaterThanOrEqual(3);
  await expect(assistant.getByText('Saved reply')).toBeVisible();
  state.current = {
    ...completed,
    messages: [...completed.messages, { role: 'assistant', content: 'Update' }],
  };
  await expect(assistant.getByText('Update', { exact: true })).toBeVisible();
});

test('a checkpoint pause shows the plan and is approved like any batch', async ({
  page,
}) => {
  const state = await showChat(page, {
    revision: 5,
    status: 'checkpoint',
    approval_mode: 'checkpoint',
    messages: [{ role: 'user', content: 'Rename my bot' }],
    checkpoint_plan: [
      {
        name: 'workspace_call',
        arguments: { operation_id: 'bot.update', arguments: { uuid: 'b1' } },
      },
    ],
    pending: [
      {
        name: 'workspace_call',
        arguments: { operation_id: 'bot.update', arguments: { uuid: 'b1' } },
        operation: {
          id: 'bot.update',
          label: { en_US: 'Update bot' },
          risk: 'write',
        },
      },
    ],
  });
  let turn: Record<string, unknown> | null = null;
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      turn = route.request().postDataJSON();
      state.current = {
        ...state.current,
        revision: 6,
        status: 'ready',
        pending: [],
      };
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: state.current }) + '\n',
      });
    },
  );

  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await expect(assistant.getByText('Approve this plan')).toBeVisible();
  await expect(
    assistant.getByLabel(/I understand this operation is dangerous/),
  ).toHaveCount(0);
  await assistant.getByRole('button', { name: 'Confirm and execute' }).click();
  await expect
    .poll(() => turn)
    .toEqual(expect.objectContaining({ revision: 5, approved: true }));
  expect(turn).not.toHaveProperty('confirm_dangerous');
});

test('a checkpoint plan lists its steps and a dangerous one needs its own confirmation', async ({
  page,
}) => {
  const state = await showChat(page, {
    revision: 7,
    status: 'checkpoint',
    approval_mode: 'checkpoint',
    messages: [{ role: 'user', content: 'Tidy up my workspace' }],
    checkpoint_plan: [
      {
        name: 'workspace_call',
        arguments: {
          operation_id: 'pipeline.update',
          arguments: { uuid: 'p1' },
        },
      },
      {
        name: 'workspace_call',
        arguments: { operation_id: 'bot.delete', arguments: { uuid: 'b1' } },
      },
    ],
    pending: [
      {
        name: 'workspace_call',
        arguments: {
          operation_id: 'pipeline.update',
          arguments: { uuid: 'p1' },
        },
        operation: {
          id: 'pipeline.update',
          label: { en_US: 'Update Chat' },
          risk: 'write',
        },
      },
      {
        name: 'workspace_call',
        arguments: { operation_id: 'bot.delete', arguments: { uuid: 'b1' } },
        operation: {
          id: 'bot.delete',
          label: { en_US: 'Delete bot' },
          risk: 'dangerous',
        },
      },
    ],
  });
  let turn: Record<string, unknown> | null = null;
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      turn = route.request().postDataJSON();
      state.current = {
        ...state.current,
        revision: 8,
        status: 'ready',
        pending: [],
        checkpoint_plan: null,
      };
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: state.current }) + '\n',
      });
    },
  );

  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  // The plan is visible step by step, not as raw JSON.
  await expect(assistant.getByText('Approve this plan')).toBeVisible();
  const steps = assistant.getByTestId('assistant-approval-item');
  await expect(steps).toHaveCount(2);
  await expect(steps.first()).toContainText('1.');
  await expect(steps.first()).toContainText('Update Chat');
  await expect(steps.last()).toContainText('2.');
  await expect(steps.last()).toContainText('Delete bot');
  await expect(
    assistant.getByText(
      'Sensitive Operation: This operation carries high risk and may be irreversible. Please verify arguments carefully before confirming.',
    ),
  ).toBeVisible();

  const confirm = assistant.getByRole('button', {
    name: 'Confirm and execute',
  });
  await expect(confirm).toBeDisabled();
  await assistant
    .getByLabel(/I understand this operation is dangerous/)
    .check();
  await expect(confirm).toBeEnabled();
  await confirm.click();
  await expect
    .poll(() => turn)
    .toEqual(
      expect.objectContaining({
        revision: 7,
        approved: true,
        confirm_dangerous: true,
      }),
    );
});

test('Auto runs its work but still stops at the choices it needs', async ({
  page,
}) => {
  const state = await showChat(page, {
    revision: 2,
    status: 'choice',
    approval_mode: 'auto',
    messages: [{ role: 'user', content: 'Set up a QQ bot' }],
    choice_plan: {
      summary: 'Choose how the bot answers.',
      fields: [
        {
          key: 'model',
          label: 'Model',
          control: 'select',
          selected: 'model-one',
          options: [
            { id: 'model-one', label: 'Model one', description: '' },
            { id: 'model-two', label: 'Model two', description: '' },
          ],
        },
      ],
    },
  });
  let turn: Record<string, unknown> | null = null;
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      turn = route.request().postDataJSON();
      state.current = {
        ...state.current,
        revision: 3,
        status: 'ready',
        choice_plan: null,
        messages: [
          { role: 'user', content: 'Set up a QQ bot' },
          { role: 'assistant', content: 'Set up.' },
        ],
      };
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: state.current }) + '\n',
      });
    },
  );

  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await expect(
    assistant.getByRole('button', { name: 'Approval mode' }),
  ).toHaveAttribute('data-mode', 'auto');
  // A choice is a decision, not work the mode may take over.
  await expect(assistant.getByText('Setup plan')).toBeVisible();
  await expect(assistant.getByText('Approve this plan')).toHaveCount(0);
  await expect(
    assistant.getByRole('button', { name: 'Confirm and execute' }),
  ).toHaveCount(0);

  const plan = assistant.getByText('Setup plan').locator('..').locator('..');
  await plan.getByRole('combobox').click();
  await page.getByRole('option', { name: 'Model two' }).click();
  await plan.getByRole('button', { name: 'Continue setup' }).click();
  await expect(assistant.getByText('Set up.', { exact: true })).toBeVisible();
  expect(turn).toMatchObject({
    revision: 2,
    choices: { model: 'model-two' },
  });
});

test('a checkpoint pause after plan writes ran asks about steps outside the plan', async ({
  page,
}) => {
  const call = (name: string) => ({
    name: 'workspace_call',
    arguments: {
      operation_id: 'pipeline.delete',
      arguments: { pipeline_uuid: name },
    },
  });
  const state = await showChat(page, {
    revision: 8,
    status: 'checkpoint',
    approval_mode: 'checkpoint',
    messages: [
      { role: 'user', content: 'Replace the old pipeline' },
      {
        role: 'tool',
        content: '{}',
        tool: {
          name: 'workspace_call',
          arguments: { operation_id: 'pipeline.create' },
          result: { ok: true },
          write: true,
          auto_approved: true,
        },
      },
    ],
    checkpoint_plan: [call('p-old')],
    pending: [
      {
        ...call('p-old'),
        operation: {
          id: 'pipeline.delete',
          label: { en_US: 'Delete pipeline' },
          risk: 'dangerous',
        },
      },
    ],
  });
  let turn: Record<string, unknown> | null = null;
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      turn = route.request().postDataJSON();
      state.current = {
        ...state.current,
        revision: 9,
        status: 'ready',
        pending: [],
      };
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: state.current }) + '\n',
      });
    },
  );

  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await expect(
    assistant.getByText('Confirm steps outside the plan'),
  ).toBeVisible();
  await expect(assistant.getByText('Approve this plan')).toHaveCount(0);
  const confirm = assistant.getByRole('button', {
    name: 'Confirm and execute',
  });
  await expect(confirm).toBeDisabled();
  await assistant
    .getByLabel(/I understand this operation is dangerous/)
    .check();
  await confirm.click();
  await expect
    .poll(() => turn)
    .toEqual(
      expect.objectContaining({
        revision: 8,
        approved: true,
        confirm_dangerous: true,
      }),
    );
});

const checkpointWrite = (operationId: string, label: string) => ({
  name: 'workspace_call',
  arguments: { operation_id: operationId, arguments: { uuid: 'x1' } },
  operation: { id: operationId, label: { en_US: label }, risk: 'write' },
});

test('a checkpoint pause the server calls outside the plan says so without guessing', async ({
  page,
}) => {
  await showChat(page, {
    revision: 4,
    status: 'checkpoint',
    approval_mode: 'checkpoint',
    checkpoint_reason: 'out_of_plan_or_dangerous',
    messages: [{ role: 'user', content: 'Add a pipeline and clean up' }],
    checkpoint_plan: [
      {
        name: 'workspace_call',
        arguments: { operation_id: 'pipeline.create', arguments: {} },
      },
    ],
    pending: [checkpointWrite('pipeline.create', 'Create pipeline')],
  });

  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  // No write ran earlier in this turn, so only the server's reason can say this.
  await expect(
    assistant.getByText('Confirm steps outside the plan'),
  ).toBeVisible({ timeout: 15000 });
  await expect(assistant.getByText('Approve this plan')).toHaveCount(0);
});

test('a checkpoint the server calls the first plan keeps its plan card after earlier writes', async ({
  page,
}) => {
  await showChat(page, {
    revision: 5,
    status: 'checkpoint',
    approval_mode: 'checkpoint',
    checkpoint_reason: 'initial_plan',
    messages: [
      { role: 'user', content: 'Rename my bot and tidy up' },
      {
        role: 'tool',
        content: '{}',
        tool: {
          name: 'workspace_call',
          arguments: { operation_id: 'bot.update' },
          result: { ok: true },
          write: true,
          auto_approved: true,
        },
      },
    ],
    checkpoint_plan: [
      {
        name: 'workspace_call',
        arguments: { operation_id: 'pipeline.update', arguments: {} },
      },
    ],
    pending: [checkpointWrite('pipeline.update', 'Update Chat')],
  });

  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  // The explicit reason wins over the transcript heuristic.
  await expect(assistant.getByText('Approve this plan')).toBeVisible({
    timeout: 15000,
  });
  await expect(
    assistant.getByText('Confirm steps outside the plan'),
  ).toHaveCount(0);
});

test('a write the member confirmed is not labelled as auto-run', async ({
  page,
}) => {
  const state = await showChat(page, {
    revision: 6,
    status: 'checkpoint',
    approval_mode: 'checkpoint',
    checkpoint_reason: 'initial_plan',
    messages: [{ role: 'user', content: 'Rename my bot' }],
    checkpoint_plan: [
      {
        name: 'workspace_call',
        arguments: { operation_id: 'bot.update', arguments: { uuid: 'b1' } },
      },
    ],
    pending: [checkpointWrite('bot.update', 'Update bot')],
  });
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      state.current = {
        ...state.current,
        revision: 7,
        status: 'ready',
        pending: [],
        checkpoint_plan: null,
        checkpoint_reason: null,
        messages: [
          { role: 'user', content: 'Rename my bot' },
          {
            role: 'tool',
            content: '{}',
            tool: {
              name: 'workspace_call',
              arguments: { operation_id: 'bot.update' },
              result: { ok: true },
              write: true,
            },
          },
          { role: 'assistant', content: 'Renamed.' },
        ],
      };
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: state.current }) + '\n',
      });
    },
  );

  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  // The panel polls the conversation, so the card is replaced while it waits.
  await assistant
    .getByRole('button', { name: 'Confirm and execute' })
    .click({ force: true });
  await expect(assistant.getByText('Renamed.', { exact: true })).toBeVisible({
    timeout: 15000,
  });
  await assistant.getByTestId('assistant-steps').click();
  // The member approved this call, so it must not claim it ran on its own.
  await expect(assistant.getByText('Auto-run')).toHaveCount(0);
});

test('a message sent during a checkpoint pause continues instead of approving', async ({
  page,
}) => {
  const state = await showChat(page, {
    revision: 3,
    status: 'checkpoint',
    approval_mode: 'checkpoint',
    checkpoint_reason: 'initial_plan',
    messages: [{ role: 'user', content: 'Tidy up my workspace' }],
    checkpoint_plan: [
      {
        name: 'workspace_call',
        arguments: { operation_id: 'pipeline.update', arguments: {} },
      },
    ],
    pending: [checkpointWrite('pipeline.update', 'Update Chat')],
  });
  let turn: Record<string, unknown> | null = null;
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      turn = route.request().postDataJSON();
      state.current = {
        ...state.current,
        revision: 4,
        status: 'ready',
        pending: [],
        checkpoint_plan: null,
        checkpoint_reason: null,
        messages: [
          { role: 'user', content: 'Actually keep it' },
          { role: 'assistant', content: 'Kept it.' },
        ],
      };
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: state.current }) + '\n',
      });
    },
  );

  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  await assistant
    .getByLabel('Describe your application…')
    .fill('Actually keep it');
  await assistant.getByRole('button', { name: 'Send' }).click();
  await expect(assistant.getByText('Kept it.', { exact: true })).toBeVisible();
  expect(turn).toMatchObject({ revision: 3, text: 'Actually keep it' });
  expect(turn).not.toHaveProperty('approved');
  expect(turn).not.toHaveProperty('confirm_dangerous');
});

const outOfQuota = {
  revision: 1,
  status: 'failed',
  error: 'model_quota_exceeded',
  model_name: 'Model',
  messages: [{ role: 'user', content: 'Build a QQ assistant' }],
};

/** The run's model comes from LangBot Models, billed to the owner's account. */
async function useLangBotModels(page: import('@playwright/test').Page) {
  await page.route('**/api/v1/user/info', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          account_uuid: 'account-playwright',
          user: 'admin@example.com',
          account_type: 'space',
          has_password: true,
        },
      },
    }),
  );
  await page.route('**/api/v1/provider/models/llm', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          models: [
            {
              uuid: 'llm-valid',
              name: 'Model',
              provider_uuid: 'provider-space',
              provider: {
                uuid: 'provider-space',
                name: 'LangBot Models',
                requester: 'space-chat-completions',
              },
              abilities: ['func_call'],
            },
          ],
        },
      },
    }),
  );
  await page.route('**/api/v1/provider/requesters', (route) =>
    route.fulfill({ json: { code: 0, data: { requesters: [] } } }),
  );
  await page.route('**/api/v1/provider/providers', (route) =>
    route.fulfill({ json: { code: 0, data: { providers: [] } } }),
  );
}

test('running out of LangBot credits offers the owner a top-up, model settings and a retry', async ({
  page,
}) => {
  const state = await showChat(page, outOfQuota);
  await useLangBotModels(page);
  let submitted: Record<string, unknown> | null = null;
  await page.route(
    '**/api/v1/assistant/conversations/*/turn/stream',
    (route) => {
      submitted = route.request().postDataJSON();
      state.current = {
        ...state.current,
        revision: 2,
        status: 'ready',
        error: null,
      };
      return route.fulfill({
        contentType: 'application/x-ndjson',
        body: JSON.stringify({ kind: 'completed', data: state.current }) + '\n',
      });
    },
  );

  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  const notice = assistant.getByTestId('assistant-quota-notice');
  await expect(notice.getByText('Out of credits')).toBeVisible();
  await expect(notice.getByText(/Top up to continue/)).toBeVisible();
  await expect(notice.getByRole('link', { name: 'Top up' })).toHaveAttribute(
    'href',
    'https://space.langbot.app/profile?tab=billing&utm_source=local_webui&utm_medium=app&utm_campaign=signup&utm_content=assistant_billing',
  );
  if (process.env.QUOTA_SHOTS)
    await assistant.screenshot({
      path: `${process.env.QUOTA_SHOTS}/owner.png`,
    });

  await notice.getByRole('button', { name: 'Model settings' }).click();
  await expect(
    page.getByRole('dialog', { name: 'Settings', exact: true }),
  ).toBeVisible();
  await page.keyboard.press('Escape');

  await notice.getByRole('button', { name: 'Retry' }).click();
  await expect(notice).toBeHidden();
  expect(submitted).toMatchObject({ revision: 1, continue_run: true });
});

test('a member who cannot top up is told who pays for LangBot credits', async ({
  page,
}) => {
  const entry = makeWorkspaceEntry('workspace-playwright', 'Playwright');
  entry.membership.role = 'operator';
  await showChat(page, outOfQuota, { workspaces: [entry] });
  await useLangBotModels(page);

  await page.goto('/home/bots');
  const notice = page
    .getByRole('dialog', { name: 'Workspace assistant' })
    .getByTestId('assistant-quota-notice');
  await expect(notice.getByText(/Ask the owner to top up/)).toBeVisible();
  await expect(notice.getByRole('link', { name: 'Top up' })).toHaveCount(0);
  await expect(
    notice.getByRole('button', { name: 'Model settings' }),
  ).toBeVisible();
  if (process.env.QUOTA_SHOTS)
    await notice.screenshot({ path: `${process.env.QUOTA_SHOTS}/member.png` });
});

test('quota reported by a model the workspace provides points at its provider', async ({
  page,
}) => {
  await showChat(page, outOfQuota);

  await page.goto('/home/bots');
  const notice = page
    .getByRole('dialog', { name: 'Workspace assistant' })
    .getByTestId('assistant-quota-notice');
  await expect(
    notice.getByText(/provider reported insufficient quota/),
  ).toBeVisible();
  await expect(notice.getByRole('link', { name: 'Top up' })).toHaveCount(0);
  await expect(
    notice.getByRole('button', { name: 'Model settings' }),
  ).toBeVisible();
  if (process.env.QUOTA_SHOTS)
    await notice.screenshot({ path: `${process.env.QUOTA_SHOTS}/own.png` });
});

test('the session list is polled only while the panel shows, and failures back off', async ({
  page,
}) => {
  test.setTimeout(60_000);
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  await page.route('**/api/v1/assistant/recommended-model', (route) =>
    route.fulfill({
      json: { code: 0, data: { uuid: 'llm-valid', name: 'Model' } },
    }),
  );
  let lists = 0;
  let failing = false;
  await page.route('**/api/v1/assistant/conversations', (route) => {
    lists += 1;
    return failing
      ? route.fulfill({ status: 500, json: { code: -1, msg: 'down' } })
      : route.fulfill({ json: { code: 0, data: { conversations: [] } } });
  });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/home/bots');
  const ask = page
    .locator('[data-slot="app-bar"]')
    .getByRole('button', { name: 'Ask assistant' });
  await expect(ask).toBeVisible();
  if ((await ask.getAttribute('aria-expanded')) === 'true') await ask.click();
  await expect(ask).toHaveAttribute('aria-expanded', 'false');
  await page.waitForTimeout(500);
  const start = lists;

  // Collapsed with no running conversation: nothing to refresh.
  await page.waitForTimeout(4000);
  expect(lists).toBe(start);

  await ask.click();
  await expect(ask).toHaveAttribute('aria-expanded', 'true');
  await expect
    .poll(() => lists - start, { timeout: 5000 })
    .toBeGreaterThanOrEqual(3);

  // A hidden tab stops polling and refreshes as soon as it is shown again.
  const setVisibility = (state: string) =>
    page.evaluate((value) => {
      Object.defineProperty(document, 'visibilityState', {
        configurable: true,
        get: () => value,
      });
      document.dispatchEvent(new Event('visibilitychange'));
    }, state);
  await setVisibility('hidden');
  await page.waitForTimeout(2000);
  const hidden = lists;
  await page.waitForTimeout(4000);
  expect(lists).toBe(hidden);
  await setVisibility('visible');
  await expect.poll(() => lists - hidden, { timeout: 1000 }).toBeGreaterThan(0);

  // A failing server is retried less and less often.
  failing = true;
  await page.waitForTimeout(2000);
  const before = lists;
  await page.waitForTimeout(6000);
  expect(lists - before).toBeLessThanOrEqual(2);

  // Collapsing stops it again.
  failing = false;
  await ask.click();
  await expect(ask).toHaveAttribute('aria-expanded', 'false');
  await page.waitForTimeout(500);
  const collapsed = lists;
  await page.waitForTimeout(4000);
  expect(lists).toBe(collapsed);
});

test('removing a negative rating does not ask for another explanation', async ({
  page,
}) => {
  await showChat(page, {
    messages: [
      { role: 'user', content: 'Check the bot' },
      { role: 'assistant', turn: 'check-bot', content: 'The bot is ready.' },
    ],
  });
  const ratings: Array<string | null> = [];
  await page.route(
    '**/api/v1/assistant/conversations/assistant-test/feedback',
    (route) => {
      ratings.push(route.request().postDataJSON().rating);
      return route.fulfill({ json: { code: 0, data: {} } });
    },
  );
  await page.goto('/home/bots');
  const down = page.getByTestId('assistant-feedback-down');
  await down.click();
  const note = page.getByRole('textbox', {
    name: 'What went wrong? (optional)',
  });
  await expect(note).toBeVisible();
  await page.getByRole('button', { name: 'Skip', exact: true }).click();
  await expect(note).toHaveCount(0);
  await expect(down).toHaveAttribute('aria-pressed', 'true');
  await down.click();
  await expect.poll(() => ratings).toEqual(['down', null]);
  await expect(down).toHaveAttribute('aria-pressed', 'false');
  await expect(note).toHaveCount(0);
});
