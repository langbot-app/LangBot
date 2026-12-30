import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
  pipelineMetadata,
} from './fixtures/langbot-api';
import type { RuntimeMachine } from '../../src/app/home/runtimes/runtimePairing';

test.use({ trace: 'off', screenshot: 'off', video: 'off' });

const path = '/home/runtimes';
const desk: RuntimeMachine = {
  runtime_id: 'rt-machine1',
  name: 'My desk',
  online: true,
  paired: true,
  mine: true,
  manageable: true,
  shared: false,
  status: 'online',
  lbctl_version: '1.2.3',
  detected: ['codex', 'opencode'],
  harnesses: ['opencode'],
  last_seen: '2026-10-18T00:00:00Z',
  missing_adapters: ['claude-code'],
  agents: [],
  pipelines: [],
  active_runs: 0,
};

async function openPanel(
  page: Page,
  items: RuntimeMachine[] = [],
  ttl = 300,
  readonly = false,
) {
  const operations: string[] = [];
  const headers: string[] = [];
  const workspace = makeWorkspaceEntry('workspace-playwright', 'Test', 'local');
  if (readonly) workspace.permissions = ['resource.view', 'workspace.view'];
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [workspace],
  });
  await page.route(/\/api\/v1\/runtimes(?:\/.*)?$/, async (route) => {
    const request = route.request();
    const op = request.method() + ' ' + new URL(request.url()).pathname;
    headers.push(request.headers()['x-workspace-id']);
    const success = (data: object) =>
      route.fulfill({ json: { code: 0, data } });
    if (request.method() === 'GET')
      return success({ items, can_pair: !readonly });
    operations.push(op);
    if (request.method() === 'POST') {
      expect(request.postDataJSON()).toEqual({ name: 'Office', shared: false });
      items.splice(0, items.length, {
        ...desk,
        name: 'Office',
        status: 'pending',
        online: false,
        detected: [],
        harnesses: [],
      });
      return success({
        runtime_id: desk.runtime_id,
        code: 'lbp_' + 'x'.repeat(32),
        expires_in: ttl,
      });
    }
    if (request.method() === 'PATCH') {
      const body = request.postDataJSON();
      expect(body).toEqual({ name: 'Team Linux', shared: true });
      items[0] = { ...items[0], ...body };
    }
    if (op === 'DELETE /api/v1/runtimes/rt-machine1') {
      items[0] = { ...items[0], online: false, status: 'revoked' };
    }
    return success({});
  });
  await page.goto(path);
  await expect(page.getByRole('heading', { name: 'Runtimes' })).toBeVisible();
  return { operations, headers };
}

async function openForm(page: Page) {
  await page.getByRole('button', { name: 'Pair runtime' }).click();
  const form = page.getByRole('dialog', { name: 'Pair runtime' });
  await form.getByLabel('Name', { exact: true }).fill('Office');
  return form;
}

test('pairing stays private and survives a pending inventory refresh before redemption', async ({
  page,
  context,
}) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  const machines: RuntimeMachine[] = [];
  const { operations, headers } = await openPanel(page, machines);
  const form = await openForm(page);
  const generate = form.getByRole('button', { name: 'Generate command' });
  const endpoint = form.getByLabel('Core URL');
  await expect(endpoint).toHaveValue(new URL(page.url()).origin);
  await expect(form.getByRole('switch')).not.toBeChecked();
  await endpoint.fill('http://example.org');
  await expect(generate).toBeDisabled();
  await endpoint.fill('https://core.example.org/base/');
  await generate.click();
  await expect(form.getByRole('timer')).toBeVisible();
  await form.getByRole('button', { name: 'Copy command' }).click();
  const copied = await page.evaluate(async () => {
    const command = await navigator.clipboard.readText();
    return (
      command ===
        'lbctl runtime pair --endpoint https://core.example.org/base --code lbp_' +
          'x'.repeat(32) &&
      ![localStorage, sessionStorage].some((s) =>
        JSON.stringify(s).includes('lbp_'),
      )
    );
  });
  expect(copied).toBe(true);
  await expect(page.getByText('Awaiting pairing', { exact: true })).toHaveCount(
    1,
  );
  await expect(form.getByRole('timer')).toBeVisible();
  machines[0] = { ...desk, name: 'Office' };
  await expect(form).not.toBeVisible({ timeout: 10000 });
  await expect(page.getByTestId('runtime-command')).toHaveCount(0);
  const row = page.getByRole('article', { name: 'Office' });
  await expect(row).toContainText('lbctl 1.2.3');
  await expect(row).toContainText('Installed, not authorized');
  await expect(row).toContainText('For a named profile');
  await expect(row).toContainText('Adapter missing');
  await expect(row).toContainText('Authorized');
  await expect(row).toContainText('Not detected');
  expect(operations).toEqual(['POST /api/v1/runtimes/pair']);
  expect([...new Set(headers)]).toEqual(['workspace-playwright']);
});

test('an expired code disappears and closing the new command cancels only the invitation', async ({
  page,
}) => {
  const { operations } = await openPanel(page, [], 2);
  const form = await openForm(page);
  await form.getByRole('button', { name: 'Generate command' }).click();
  await expect(form.getByRole('timer')).toBeVisible();
  await expect(form.getByText(/code expired/)).toBeVisible({ timeout: 7000 });
  await expect(form.getByTestId('runtime-command')).toHaveCount(0);
  await form.getByRole('button', { name: 'Generate command' }).click();
  await expect(form.getByTestId('runtime-command')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect
    .poll(() => operations)
    .toEqual([
      'POST /api/v1/runtimes/pair',
      'POST /api/v1/runtimes/pair',
      'DELETE /api/v1/runtimes/pair/rt-machine1',
    ]);
});

test('changing name and sharing retains identity, reviews bindings before revoke and never reassigns', async ({
  page,
}) => {
  const { operations } = await openPanel(page, [
    {
      ...desk,
      online: false,
      status: 'offline',
      agents: [{ uuid: 'assistant', name: 'Review assistant' }],
      pipelines: [{ uuid: 'chat', name: 'Team chat' }],
      active_runs: 1,
    },
  ]);
  const item = page.getByRole('article', { name: desk.name });
  await expect(item).toContainText('Offline');
  await expect(item).toContainText('lbctl runtime connect --profile default');
  await expect(item).toContainText('For a named profile');
  await expect(item.getByRole('link', { name: /Create agent/ })).toHaveCount(0);
  await item.getByRole('button', { name: 'Edit' }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Name', { exact: true }).fill('Team Linux');
  await dialog.getByRole('switch').click();
  await dialog.getByRole('button', { name: 'Save' }).click();
  const shared = page.getByRole('article', { name: 'Team Linux' });
  await shared.getByRole('button', { name: 'Edit' }).click();
  await dialog.getByRole('switch').click();
  await expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await shared.getByRole('button', { name: 'Revoke' }).click();
  await expect(dialog).toContainText('Active runs 1');
  await expect(
    dialog.getByRole('link', { name: 'Review assistant' }),
  ).toHaveAttribute('href', '/home/agents?id=assistant');
  await expect(dialog.getByRole('link', { name: 'Team chat' })).toHaveAttribute(
    'href',
    '/home/pipelines?id=chat',
  );
  await dialog.getByRole('button', { name: 'Revoke' }).click();
  await expect(shared).toContainText('Revoked');
  await expect(shared.getByRole('button', { name: 'Edit' })).toHaveCount(0);
  expect(operations).toEqual([
    'PATCH /api/v1/runtimes/rt-machine1',
    'DELETE /api/v1/runtimes/rt-machine1',
  ]);
});

test('two hosts offer OpenCode and the chosen machine initializes the existing Agent form', async ({
  page,
}) => {
  const target = {
    ...desk,
    name: 'Team server',
    runtime_id: 'rt-machine2',
    mine: false,
    manageable: false,
    shared: true,
  };
  const id = 'runtime:rt-machine2/opencode';
  const label = {
    en_US: 'OpenCode · Team server (lbctl)',
    zh_Hans: 'OpenCode · Team server (lbctl)',
  };
  await openPanel(page, [desk, target]);
  await page.route('**/api/v1/agents/_/metadata', (route) => {
    const tab = pipelineMetadata().configs[0];
    const [selector, local] = tab.stages;
    return route.fulfill({
      json: {
        code: 0,
        data: {
          runner_config: {
            ...tab,
            stages: [
              {
                ...selector,
                config: [
                  {
                    ...selector.config[0],
                    options: [
                      { name: local.name, label: local.label },
                      { name: id, label },
                    ],
                  },
                ],
              },
              local,
              { name: id, label, config: [] },
            ],
          },
        },
      },
    });
  });
  const card = page.getByRole('article', { name: 'Team server' });
  await expect(card.getByRole('button', { name: 'Revoke' })).toHaveCount(0);
  await card.getByRole('link', { name: /Create agent · OpenCode/ }).click();
  const form = page.locator('#agent-create-form');
  await expect(form.getByRole('combobox')).toContainText(label.en_US);
  await expect(form).toContainText('Messages, attachments');
  await expect(
    page.getByText('Set a name and icon', { exact: true }),
  ).toBeVisible();
  await form.locator('input[name="name"]').fill('Review assistant');
  const create = page.waitForRequest(
    (req) => req.method() === 'POST' && req.url().endsWith('/api/v1/agents'),
  );
  await page.getByRole('button', { name: 'Submit', exact: true }).click();
  expect((await create).postDataJSON()).toMatchObject({
    kind: 'agent',
    component_ref: id,
    config: { runner: { id }, allowed_workspace_operations: [] },
  });
});

test('a stale deep link cannot create a runner on another machine', async ({
  page,
}) => {
  await openPanel(page, [desk]);
  await page.getByRole('link', { name: /Create agent · OpenCode/ }).click();
  await expect(
    page
      .getByRole('alert')
      .filter({ hasText: 'Selected runner is unavailable' }),
  ).toBeVisible();
  await page.locator('input[name="name"]').fill('Review assistant');
  await expect(
    page.getByRole('button', { name: 'Submit', exact: true }),
  ).toBeDisabled();
});

test('read-only members can see a shared host and an empty native runtime without management controls', async ({
  page,
}) => {
  await page.setViewportSize({ width: 375, height: 760 });
  await openPanel(
    page,
    [
      { ...desk, shared: true, mine: false, manageable: false },
      {
        ...desk,
        runtime_id: 'local',
        name: 'Core',
        mine: false,
        manageable: false,
        shared: true,
        paired: false,
        detected: [],
        harnesses: [],
        missing_adapters: [],
      },
    ],
    300,
    true,
  );
  const local = page.getByRole('article', { name: 'Core' });
  await expect(local).toContainText('On the Core host');
  await expect(local.getByText('Not detected', { exact: true })).toHaveCount(5);
  await expect(
    page.getByRole('button', { name: /Pair runtime|Revoke/ }),
  ).toHaveCount(0);
  await expect(page.getByRole('link', { name: /Create agent/ })).toHaveCount(0);
  expect(
    await local.evaluate(
      (el) => el.getBoundingClientRect().right <= window.innerWidth,
    ),
  ).toBeTruthy();
});

test('prompts, new agents and chats use a machine only after an explicit selection', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const runtime = 'runtime:LocalAgent/opencode';
  const label = {
    en_US: 'OpenCode · Work laptop',
    zh_Hans: 'OpenCode · Work laptop',
  };
  const other = 'runtime:other-LocalAgent/opencode';
  const tab = pipelineMetadata().configs[0];
  const selector = tab.stages[0];
  const runner = {
    ...tab,
    stages: [
      {
        ...selector,
        config: [
          {
            ...selector.config[0],
            default: runtime,
            options: [
              { name: runtime, label },
              { name: other, label },
            ],
          },
        ],
      },
      ...[runtime, other].map((name) => ({
        name,
        label,
        config: [
          {
            id: 'session-prompt',
            name: 'session-prompt',
            type: 'prompt-editor',
            label,
            default: [],
          },
        ],
      })),
    ],
  };
  await page.route('**/api/v1/agents/_/metadata', (route) =>
    route.fulfill({ json: { code: 0, data: { runner_config: runner } } }),
  );
  await page.route('**/api/v1/pipelines/_/metadata', (route) =>
    route.fulfill({ json: { code: 0, data: { configs: [runner] } } }),
  );
  await page.route(
    '**/api/v1/space-share/prompts/library/team/review',
    (route) =>
      route.fulfill({
        json: {
          code: 0,
          data: {
            prompt: {
              name: 'review',
              author: 'team',
              kind: 'agent',
              label: { en_US: 'Review', zh_Hans: 'Review' },
              description: { en_US: 'QA', zh_Hans: 'QA' },
              language: 'en_US',
              version: 1,
              messages: [{ role: 'system', content: 'Summarize changes.' }],
            },
          },
        },
      }),
  );
  await page.goto('/home/agents?id=new');
  const form = page.locator('#agent-create-form');
  await expect(form.getByRole('combobox')).toBeEnabled();
  await expect(form.getByRole('combobox')).not.toContainText(label.en_US);
  await page.getByRole('radio', { name: /^Agent/ }).click();
  await expect(form.getByRole('combobox')).not.toContainText(label.en_US);
  await page.goto('/home/use-prompt?prompt=team%2Freview');
  const apply = page.getByRole('button', { name: 'Create and apply' });
  const select = page
    .getByRole('combobox')
    .filter({ hasText: 'Choose a runner' });
  await expect(apply).toBeDisabled();
  await select.click();
  await expect(
    page.getByRole('option', {
      name: label.en_US + ' #other-LocalAgent',
      exact: true,
    }),
  ).toBeVisible();
  await page
    .getByRole('option', { name: label.en_US + ' #LocalAgent', exact: true })
    .click();
  await expect(apply).toBeEnabled();
  await expect(page.getByText(/Messages, attachments/)).toBeVisible();
  await page.getByRole('radio', { name: 'Chat', exact: true }).click();
  await expect(apply).toBeDisabled();
  await expect(select).toBeVisible();
});
