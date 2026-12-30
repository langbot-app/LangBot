import { expect, test, type Locator, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  pipelineMetadata,
} from './fixtures/langbot-api';

const primary = 'gpt-5.2-pro-2025-12-11';
const fallback =
  'openai/enterprise-southeastasia-gpt-5.2-pro-long-context-2025-12-11';
const types = ['embedding', 'rerank', 'asr', 'tts'];
const runner = 'plugin:langbot-team/LocalAgent/default';

async function installModels(page: Page, assistant = false) {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: assistant,
  });
  const mock = (path: string, data: unknown) =>
    page.route('**/api/v1/' + path, (route) =>
      route.fulfill({ json: { code: 0, data } }),
    );
  await mock('user/info', {
    account_uuid: 'account-playwright',
    account_type: 'space',
    user: 'admin@example.com',
    has_password: true,
  });
  const provider = {
    uuid: 'provider',
    name: 'LangBot Models',
    requester: 'space-chat-completions',
  };
  await mock('provider/providers', { providers: [provider] });
  const models = [primary, fallback].map((name, i) => ({
    name,
    uuid: i ? 'llm-backup' : 'llm-valid',
    provider_uuid: provider.uuid,
    provider,
    abilities: ['func_call', 'reasoning', 'vision'],
    reasoning_capabilities: {
      supported: true,
      levels: ['provider_default', 'high'],
    },
  }));
  await mock('system/model-availability', {
    models: models.map(({ uuid, name }) => ({
      uuid,
      model_id: name,
      input_credits: 25,
      output_credits: 125,
      availability: { up: true },
    })),
  });
  await mock('provider/models/llm', { models });
  if (assistant) {
    await mock('assistant/recommended-model', {
      uuid: 'llm-backup',
      name: fallback,
    });
    return;
  }
  for (const type of types) await mock('provider/models/' + type, { models });
  await mock('plugins', {
    plugins: [
      {
        enabled: true,
        manifest: {
          manifest: {
            metadata: {
              name: 'LocalAgent',
              author: 'langbot-team',
              label: { en_US: 'Local Agent' },
              description: { en_US: 'A test engine' },
            },
          },
        },
      },
    ],
  });
  await page.routeWebSocket('**/api/v1/pipelines/**/ws/connect**', (ws) => {
    ws.onMessage((raw) => {
      if (JSON.parse(String(raw)).type === 'authenticate')
        ws.send(
          JSON.stringify({
            type: 'connected',
            connection_id: 'fixture',
            session_type: 'person',
          }),
        );
    });
  });
  const metadata = pipelineMetadata().configs[0];
  const otherFields = types.map((type) => ({
    name: type,
    id: type,
    type: type + '-model-selector',
    label: { en_US: type },
    default: 'llm-backup',
  }));
  await mock('pipelines/_/metadata', {
    configs: [
      {
        ...metadata,
        stages: metadata.stages.map((stage) =>
          stage.name === runner
            ? { ...stage, config: [...stage.config, ...otherFields] }
            : stage,
        ),
      },
    ],
  });
  await mock('pipelines/layout', {
    pipeline: {
      uuid: 'layout',
      name: 'Selector sizing',
      description: '',
      config: {
        ai: {
          runner: { id: runner },
          runner_config: {
            [runner]: {
              model: { primary: 'llm-valid', fallbacks: ['llm-backup'] },
              ...Object.fromEntries(types.map((type) => [type, 'llm-backup'])),
            },
          },
        },
        output: {},
      },
    },
  });
}

// Measure rendered text, not just the outer select, which can clip its children.
async function expectNameVisible(trigger: Locator, name: string) {
  const label = trigger.locator('[data-model-name]');
  await expect(label).toHaveText(name);
  const fits = await label.evaluate((node) => {
    const picker = node.closest('[role="combobox"], [role="option"]')!;
    const box = picker.getBoundingClientRect();
    const range = document.createRange();
    range.selectNodeContents(node);
    const text = range.getBoundingClientRect();
    const icons = [...picker.querySelectorAll('svg, [data-model-pricing]')].map(
      (icon) => icon.getBoundingClientRect(),
    );
    return (
      text.width > 0 &&
      text.left >= box.left - 1 &&
      text.right <= box.right + 1 &&
      text.top >= box.top - 1 &&
      text.bottom <= box.bottom + 1 &&
      node.scrollWidth <= node.clientWidth + 1 &&
      icons.every(
        (icon) =>
          icon.width === 0 ||
          icon.left >= text.right - 1 ||
          icon.right <= text.left + 1 ||
          icon.top >= text.bottom - 1 ||
          icon.bottom <= text.top + 1,
      )
    );
  });
  expect(fits).toBe(true);
}

test('narrow form columns prioritize primary and fallback names over pricing and thinking controls', async ({
  page,
}, testInfo) => {
  await installModels(page);
  await page.setViewportSize({ width: 1480, height: 960 });
  await page.goto('/home/pipelines?id=layout&tab=config');
  const editor = page.getByTestId('chat-config');
  const choices = editor.locator('[data-model-group]');
  const first = editor.locator('[data-model-row=primary]');
  const second = editor.locator('[data-model-row=fallback]');
  await expect(first).toBeVisible();
  for (const width of [460, 264]) {
    await choices.evaluate((node, width) => {
      node.style.width = width + 'px';
      node.style.maxWidth = '100%';
    }, width);
    for (const [row, name] of [
      [first, primary],
      [second, fallback],
    ] as const) {
      const trigger = row.getByRole('combobox');
      await expectNameVisible(trigger, name);
      await expect(trigger.locator('[data-model-pricing]')).toBeHidden();
      const field = await trigger.boundingBox();
      const thinking = await row
        .getByRole('button', { name: /Reasoning level/ })
        .boundingBox();
      expect(thinking!.y).toBeGreaterThanOrEqual(field!.y + field!.height - 1);
      expect(
        await row.evaluate((node) => node.scrollWidth <= node.clientWidth + 1),
      ).toBe(true);
    }
    await choices.screenshot({
      path: testInfo.outputPath('primary-' + width + '.png'),
    });
  }
  await first.getByRole('combobox').click();
  const choice = page.getByRole('option').filter({ hasText: fallback });
  await expectNameVisible(choice, fallback);
  await expect(choice.locator('[data-model-pricing]')).toContainText(
    '25 / 125',
  );
  await expect(choice.locator('[data-model-abilities]')).toBeVisible();
  await choice.click();
  await expectNameVisible(first.getByRole('combobox'), fallback);
  const other = editor.getByRole('combobox').filter({ hasText: fallback });
  await expect(other).toHaveCount(types.length + 2);
  for (const trigger of await other.all())
    await expectNameVisible(trigger, fallback);
});

test('wide model controls retain pricing and narrow phone menus wrap full identifiers', async ({
  page,
}, testInfo) => {
  await page.emulateMedia({ colorScheme: 'dark' });
  await installModels(page);
  await page.setViewportSize({ width: 2048, height: 1024 });
  await page.goto('/home/pipelines?id=layout&tab=config');
  const group = page.locator('[data-model-group]');
  const primaryPicker = group
    .locator('[data-model-row=primary]')
    .getByRole('combobox');
  await expect(primaryPicker.locator('[data-model-pricing]')).toBeVisible();
  await expectNameVisible(primaryPicker, primary);
  await group.screenshot({ path: testInfo.outputPath('desktop-dark.png') });
  await page.setViewportSize({ width: 375, height: 812 });
  await expect(primaryPicker.locator('[data-model-abilities]')).toBeHidden();
  await expectNameVisible(primaryPicker, primary);
  await expectNameVisible(
    group.locator('[data-model-row=fallback]').getByRole('combobox'),
    fallback,
  );
  await group.screenshot({ path: testInfo.outputPath('phone-dark.png') });
  await primaryPicker.click();
  const choice = page.getByRole('option').filter({ hasText: fallback });
  await expectNameVisible(choice, fallback);
  const list = page.getByRole('listbox');
  const bounds = await list.boundingBox();
  expect(bounds!.x).toBeGreaterThanOrEqual(0);
  expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(376);
  await list.screenshot({ path: testInfo.outputPath('menu-dark.png') });
});

test('assistant keeps the full model identifier in its compact trigger', async ({
  page,
}, testInfo) => {
  await installModels(page, true);
  await page.goto('/home/bots');
  const assistant = page.getByRole('dialog', { name: 'Workspace assistant' });
  const trigger = assistant.getByRole('combobox', { name: 'Select Model' });
  await trigger.click();
  await page.getByRole('option').filter({ hasText: fallback }).click();
  await expectNameVisible(trigger, fallback);
  await assistant.screenshot({ path: testInfo.outputPath('assistant.png') });
});
