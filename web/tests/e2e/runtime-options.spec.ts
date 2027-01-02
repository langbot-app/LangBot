import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  pipelineMetadata,
} from './fixtures/langbot-api';

const desk = 'runtime:desk/codex';
const lab = 'runtime:lab/codex';
const claude = 'runtime:desk/claude-code';
const openCode = 'runtime:desk/opencode';
const key = 'runtime-options';
const machines = [
  { name: desk, label: { en_US: 'Codex · Desk' } },
  { name: lab, label: { en_US: 'Codex · Lab' } },
  { name: claude, label: { en_US: 'Claude Code · Desk' } },
  { name: openCode, label: { en_US: 'OpenCode · Desk' } },
];
const runtime = (page: Page) => page.getByTestId('runtime-options');
const toggle = (page: Page) =>
  runtime(page).locator('button[aria-expanded]').first();

async function choose(page: Page, label: string, name: string) {
  await page.getByRole('combobox', { name: label, exact: true }).click();
  await page.getByRole('option', { name, exact: true }).click();
}

async function editor(
  page: Page,
  runner = desk,
  saved: Record<string, string> = {},
) {
  await installLangBotApiMocks(page, { authenticated: true });
  const agent = {
    uuid: 'options',
    name: 'Review',
    kind: 'agent',
    supported_event_patterns: ['*'],
    config: {
      runner: { id: runner },
      runner_config: { [runner]: { [key]: saved, hidden: 'keep' } },
    },
  };
  const tab = pipelineMetadata().configs[0];
  const [select, local] = tab.stages;
  await page.route('**/api/v1/agents/options', async (route) => {
    if (route.request().method() === 'PUT')
      Object.assign(agent, route.request().postDataJSON());
    await route.fulfill({ json: { code: 0, data: { agent } } });
  });
  await page.route('**/api/v1/agents/_/metadata', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          platform_tools: [],
          host_tools: [],
          workspace_operations: [],
          runner_config: {
            ...tab,
            stages: [
              {
                ...select,
                config: [
                  {
                    ...select.config[0],
                    options: [
                      ...machines,
                      { name: local.name, label: local.label },
                    ],
                  },
                ],
              },
              local,
              ...machines.map(({ name, label }) => ({
                name,
                label,
                config: [
                  {
                    name: key,
                    type: key,
                    id: name + '.' + key,
                    label: { en_US: 'Runtime model' },
                    default: {},
                  },
                ],
              })),
            ],
          },
        },
      },
    }),
  );
  return agent;
}

async function save(page: Page) {
  const result = page.waitForResponse(
    (r) =>
      r.url().endsWith('/api/v1/agents/options') &&
      r.request().method() === 'PUT',
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await result;
}

test('read the active runtime automatically per machine and provider, then persist the model and effort', async ({
  page,
}) => {
  const agent = await editor(page);
  const requests: string[] = [];
  await page.route('**/api/v1/runtimes/*/options', (route) => {
    const request = route.request();
    const { harness, provider, model } = request.postDataJSON();
    expect(['codex', 'opencode']).toContain(harness);
    expect(request.headers()['x-workspace-id']).toBeTruthy();
    const node = new URL(request.url()).pathname.split('/').at(-2);
    requests.push([node, provider, model].join(':'));
    return route.fulfill({
      json: {
        code: 0,
        data: {
          current_model:
            model ||
            (harness === 'opencode'
              ? 'other/code'
              : node === 'lab'
                ? 'lab-current'
                : provider === 'office'
                  ? 'office-model'
                  : 'base'),
          current_effort: 'low',
          providers: node === 'desk' ? ['office'] : ['lab-only'],
          models: [{ id: provider === 'office' ? 'office-model' : 'base' }],
          efforts: model === 'office-model' ? ['low', 'high'] : ['low'],
        },
      },
    });
  });
  await page.goto('/home/agents?id=options');
  await expect(toggle(page)).toHaveText('base · Low');
  expect(requests).toEqual(['desk::']);
  await choose(page, 'Runner', 'OpenCode · Desk');
  await expect(toggle(page)).toHaveText('other/code · Low');
  await choose(page, 'Runner', 'Codex · Desk');
  await expect(toggle(page)).toHaveText('base · Low');
  await toggle(page).click();
  for (const [label, value] of [
    ['Model Provider', 'Not specified'],
    ['Model Name', 'base'],
    ['Reasoning level', 'Low'],
  ]) {
    await expect(
      runtime(page).getByRole('combobox', { name: label }),
    ).toHaveText(value);
  }
  expect(requests).toHaveLength(3);
  await choose(page, 'Model Provider', 'office');
  await choose(page, 'Model Name', 'office-model');
  await choose(page, 'Reasoning level', 'High');
  await choose(page, 'Runner', 'Codex · Lab');
  await expect(toggle(page)).toHaveText('lab-current · Low');
  await toggle(page).click();
  await choose(page, 'Model Provider', 'lab-only');
  await choose(page, 'Runner', 'Codex · Desk');
  await expect(toggle(page)).toContainText('office-model');
  await save(page);
  expect(agent.config.runner_config[desk]).toEqual({
    hidden: 'keep',
    [key]: { provider: 'office', model: 'office-model', effort: 'high' },
  });
  expect(agent.config.runner_config[lab][key]).toEqual({
    provider: 'lab-only',
  });
  expect(requests).toContain('lab::');
  await page.reload();
  await expect(toggle(page)).toContainText('office-model');
  await toggle(page).click();
  await expect(
    runtime(page).getByRole('combobox', { name: 'Reasoning level' }),
  ).toContainText('High');
  await expect.poll(() => requests.at(-1)).toBe('desk:office:office-model');
});

test('OpenCode only saves a provider together with its model', async ({
  page,
}) => {
  const agent = await editor(page, openCode);
  await page.route('**/api/v1/runtimes/desk/options', (route) => {
    const { harness } = route.request().postDataJSON();
    expect(harness).toBe('opencode');
    return route.fulfill({
      json: {
        code: 0,
        data: {
          current_model: route.request().postDataJSON().model || 'lab/model',
          providers: ['work', 'lab'],
          models: ['work', 'lab'].map((p) => ({
            id: p + '/model',
            provider: p,
            efforts: [],
          })),
          efforts: ['medium'],
        },
      },
    });
  });
  await page.goto('/home/agents?id=options');
  await toggle(page).click();
  await expect(
    runtime(page).getByRole('combobox', { name: 'Model Provider' }),
  ).toHaveText('lab');
  await choose(page, 'Model Provider', 'work');
  const model = runtime(page).getByRole('combobox', { name: 'Model Name' });
  await model.click();
  await expect(page.getByRole('option', { name: 'lab/model' })).toHaveCount(0);
  await page.getByRole('option', { name: 'work/model' }).click();
  await expect(toggle(page)).toHaveText(
    'work/model · Unable to read reasoning level',
  );
  await expect(
    runtime(page).getByRole('combobox', { name: 'Reasoning level' }),
  ).toHaveText('Unable to read');
  await choose(page, 'Model Provider', 'lab');
  await expect(model).toHaveText('Select Model');
  await save(page);
  expect(agent.config.runner_config[openCode][key]).toEqual({
    provider: 'work',
    model: 'work/model',
  });
});

test('a failed discovery keeps the saved choice and allows a retry or explicit reset', async ({
  page,
}) => {
  const saved = { provider: 'old', model: 'former', effort: 'high' };
  const agent = await editor(page, desk, saved);
  let fail = true;
  await page.route('**/api/v1/runtimes/desk/options', (route) =>
    fail
      ? route.fulfill({ status: 503, json: { code: 'runtime_unavailable' } })
      : route.fulfill({
          json: {
            code: 0,
            data: { providers: ['lab'], models: [], efforts: [] },
          },
        }),
  );
  await page.goto('/home/agents?id=options');
  await toggle(page).click();
  await expect(runtime(page).getByRole('status')).toContainText(
    'Check the runtime',
  );
  await expect(toggle(page)).toContainText('former');
  fail = false;
  await runtime(page).getByRole('button', { name: 'Refresh' }).click();
  await expect(runtime(page).getByRole('status')).toContainText('unavailable');
  await expect(toggle(page)).toContainText('former');
  await choose(page, 'Model Provider', 'Clear override');
  await save(page);
  expect(agent.config.runner_config[desk][key]).toEqual({});
});

test('a late options response cannot replace a newer provider catalog', async ({
  page,
}) => {
  await editor(page);
  let release!: () => void;
  const slow = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route('**/api/v1/runtimes/desk/options', async (route) => {
    const { provider } = route.request().postDataJSON();
    if (provider === 'first') await slow;
    await route.fulfill({
      json: {
        code: 0,
        data: {
          providers: ['first', 'last'],
          models: [{ id: (provider || 'base') + '-model' }],
          efforts: [],
        },
      },
    });
  });
  await page.goto('/home/agents?id=options');
  await toggle(page).click();
  const started = page.waitForRequest(
    (request) =>
      request.url().endsWith('/desk/options') &&
      request.postDataJSON().provider === 'first',
  );
  await choose(page, 'Model Provider', 'first');
  await started;
  await choose(page, 'Model Provider', 'last');
  await runtime(page).getByRole('combobox', { name: 'Model Name' }).click();
  await expect(page.getByRole('option', { name: 'last-model' })).toBeVisible();
  release();
  await page.getByRole('option', { name: 'last-model' }).click();
  await expect(toggle(page)).toHaveText(
    'last · last-model · Unable to read reasoning level',
  );
});

test('refresh reads each value independently and never uses a choice as a reading', async ({
  page,
}) => {
  await editor(page);
  const answers = [
    { current_model: 'outside-menu' },
    { current_effort: 'high' },
    { models: [{ id: 'first' }], efforts: ['low'] },
    { current_model: 'available', current_effort: 'low' },
  ];
  await page.route('**/api/v1/runtimes/desk/options', (route) =>
    answers.length
      ? route.fulfill({
          json: {
            code: 0,
            data: {
              providers: [],
              models: [],
              efforts: [],
              ...answers.shift(),
            },
          },
        })
      : route.fulfill({ status: 503, json: { code: 'runtime_unavailable' } }),
  );
  await page.goto('/home/agents?id=options');
  await expect(toggle(page)).toHaveText(
    'outside-menu · Unable to read reasoning level',
  );
  await toggle(page).click();
  const field = (name: string) => runtime(page).getByRole('combobox', { name });
  const refresh = () =>
    runtime(page).getByRole('button', { name: 'Refresh' }).click();
  await expect(field('Model Name')).toHaveText('outside-menu');
  await expect(field('Reasoning level')).toHaveText('Unable to read');
  await expect(field('Reasoning level')).toBeDisabled();
  await refresh();
  await expect(toggle(page)).toHaveText('Unable to read model · High');
  await expect(field('Model Name')).toHaveText('Unable to read');
  await refresh();
  await expect(toggle(page)).toHaveText(
    'Unable to read model or reasoning level',
  );
  await expect(field('Reasoning level')).toBeEnabled();
  await refresh();
  await expect(toggle(page)).toHaveText('available · Low');
  await refresh();
  await expect(toggle(page)).toHaveText(
    'Unable to read model or reasoning level',
  );
  await expect(runtime(page).getByRole('status')).toContainText(
    'Check the runtime',
  );
});

test('a manual override can be cleared without pinning the reading', async ({
  page,
}) => {
  const agent = await editor(page, desk, { model: 'former', effort: 'high' });
  await page.route('**/api/v1/runtimes/desk/options', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          current_model: 'now',
          current_effort: 'low',
          providers: [],
          models: [{ id: 'now' }],
          efforts: ['low'],
        },
      },
    }),
  );
  await page.goto('/home/agents?id=options');
  await expect(toggle(page)).toHaveText('former · High');
  await toggle(page).click();
  await choose(page, 'Model Name', 'Clear override');
  await expect(toggle(page)).toHaveText('now · Low');
  await save(page);
  expect(agent.config.runner_config[desk][key]).toEqual({});
});

test('a resolved Claude version can be displayed without selecting a symbolic effort', async ({
  page,
}) => {
  await editor(page, claude);
  await page.route('**/api/v1/runtimes/desk/options', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          current_model: 'Opus 5.6',
          providers: [],
          models: [{ id: 'default' }, { id: 'opus' }],
          efforts: ['default', 'medium'],
        },
      },
    }),
  );
  await page.goto('/home/agents?id=options');
  await expect(toggle(page)).toHaveText(
    'Opus 5.6 · Unable to read reasoning level',
  );
  await toggle(page).click();
  await expect(
    runtime(page).getByRole('combobox', { name: 'Model Name' }),
  ).toHaveText('Opus 5.6');
  await runtime(page)
    .getByRole('combobox', { name: 'Reasoning level' })
    .click();
  await expect(page.getByRole('option')).toHaveText(['Medium']);
  await page.keyboard.press('Escape');
  await expect(
    page.getByRole('button', { name: 'Save', exact: true }),
  ).toBeDisabled();
});
