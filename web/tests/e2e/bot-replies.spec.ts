import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  pipelineMetadata,
} from './fixtures/langbot-api';

const repliesUrl = '/home/bots?id=community&tab=replies';
const engine = 'plugin:langbot-team/LocalAgent/default';
const engineConfig = {
  model: { primary: 'llm-valid', fallbacks: [] },
  prompt: [{ role: 'system', content: 'Be helpful' }],
  'knowledge-bases': ['support-docs'],
  'max-tool-iterations': 22,
};
const ai = {
  runner: { id: engine, 'expire-time': 300 },
  runner_config: {
    [engine]: engineConfig,
    'plugin:example/Other/default': { untouched: true },
  },
};

async function mockReplies(page: Page) {
  await installLangBotApiMocks(page, { authenticated: true });
  const mock = (path: string, data: unknown) =>
    page.route('**/api/v1/' + path, (route) =>
      route.fulfill({ json: { code: 0, data } }),
    );
  const binding = {
    target_type: 'pipeline',
    target_uuid: 'support',
    event_pattern: 'message.received',
    enabled: true,
    priority: 0,
    filters: [],
  };
  const bot = {
    uuid: 'community',
    name: 'Community',
    enable: false,
    adapter: 'playwright-adapter',
    adapter_config: {},
    event_bindings: [binding],
  };
  await mock('platform/bots/community', { bot });
  await mock('platform/bots', {
    bots: [
      bot,
      // Sharing also matters when the other bot uses several Chats.
      {
        ...bot,
        uuid: 'second',
        name: 'Product team',
        event_bindings: [binding, { ...binding, target_uuid: 'other' }],
      },
    ],
  });
  const chat = { uuid: 'support', name: 'Support', kind: 'pipeline' };
  await mock('agents', { agents: [chat] });
  const metadata = pipelineMetadata().configs[0];
  const prompt = {
    id: 'prompt',
    name: 'prompt',
    type: 'prompt-editor',
    required: true,
    label: { en_US: 'Prompt' },
    default: [{ role: 'system', content: '' }],
  };
  await mock('pipelines/_/metadata', {
    configs: [
      {
        ...metadata,
        stages: metadata.stages.map((stage) =>
          stage.name === engine
            ? { ...stage, config: [...stage.config, prompt] }
            : stage,
        ),
      },
    ],
  });

  const writes: { path: string; revision?: string; body: unknown }[] = [];
  page.on('request', (request) => {
    if (request.method() === 'PUT')
      writes.push({
        path: new URL(request.url()).pathname,
        revision: request.headers()['x-langbot-config-revision'],
        body: request.postDataJSON(),
      });
  });
  const state = { ai: ai as object | null, writes };
  await page.route('**/api/v1/pipelines/support', (route) => {
    if (route.request().method() === 'PUT')
      return route.fulfill({
        json: { code: 0, data: { revision: 'saved-revision' } },
      });
    if (!state.ai)
      return route.fulfill({
        status: 404,
        json: { code: -1, msg: 'Chat not found' },
      });
    return route.fulfill({
      json: {
        code: 0,
        data: {
          pipeline: {
            ...chat,
            config_revision: 'initial-revision',
            config: {
              ai: state.ai,
              output: { misc: { arbitrary: true } },
            },
          },
        },
      },
    });
  });
  return state;
}

test('a shared reply edit writes only the Chat AI section and advances its own revision', async ({
  page,
}) => {
  const { writes } = await mockReplies(page);
  await page.goto(repliesUrl);
  const panel = page.getByTestId('bot-replies');
  const save = panel.getByTestId('bot-replies-save');
  const trial = panel.getByTestId('bot-replies-test');
  await expect(panel.getByTestId('bot-replies-shared')).toContainText(
    'Product team',
  );
  await expect(panel.getByTestId('bot-replies-full')).toHaveAttribute(
    'href',
    '/home/agents?id=support&tab=config',
  );
  await expect(panel.getByTestId('chat-manage-tools')).toHaveCount(0);
  await expect(trial).toBeVisible();
  await expect(save).toBeDisabled();
  const instructions = panel.getByRole('textbox', {
    name: 'Preset instructions',
  });
  await expect(instructions).toHaveValue('Be helpful');
  for (const [index, content] of [
    'Guide visitors',
    'Answer briefly',
  ].entries()) {
    await instructions.fill(content);
    await expect(save).toBeEnabled();
    await expect(trial).toHaveCount(0);
    expect(writes).toHaveLength(index);
    await save.click();
    await expect(trial).toBeVisible();
    await expect(save).toBeDisabled();
    expect(writes).toHaveLength(index + 1);
    expect(writes[index]).toEqual({
      path: '/api/v1/pipelines/support',
      revision: index === 0 ? 'initial-revision' : 'saved-revision',
      body: {
        config: {
          ai: {
            ...ai,
            runner_config: {
              ...ai.runner_config,
              [engine]: {
                ...engineConfig,
                prompt: [{ role: 'system', content }],
              },
            },
          },
        },
      },
    });
  }
});

test('legacy or missing Chat settings never turn into a new configuration on load', async ({
  page,
}) => {
  const state = await mockReplies(page);
  state.ai = { runner: 'old-binding' };
  await page.goto(repliesUrl);
  const panel = page.getByTestId('bot-replies');
  const save = panel.getByTestId('bot-replies-save');
  const trial = panel.getByTestId('bot-replies-test');
  await expect(
    panel.getByText(/Legacy configuration is read-only/),
  ).toBeVisible();
  await expect(panel.getByTestId('chat-config')).toHaveCount(0);
  await expect(save).toBeDisabled();
  await expect(trial).toHaveCount(0);

  state.ai = null;
  await page.reload();
  const retry = panel.getByRole('button', { name: 'Retry' });
  await expect(retry).toBeVisible();
  await expect(save).toBeDisabled();
  await expect(trial).toHaveCount(0);

  // An explicitly empty engine is editable, but never chosen or saved by default.
  state.ai = { runner: { id: '' }, runner_config: {} };
  await retry.click();
  const enginePicker = panel.getByRole('combobox', { name: 'AI engine' });
  await expect(enginePicker).toBeVisible();
  await expect(save).toBeDisabled();
  await expect(trial).toHaveCount(0);
  await enginePicker.click();
  await page.getByRole('option', { name: /Local Agent/ }).click();
  await expect(save).toBeEnabled();
  await expect(trial).toHaveCount(0);
  expect(state.writes).toEqual([]);
});
