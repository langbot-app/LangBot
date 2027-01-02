import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
  pipelineMetadata,
} from './fixtures/langbot-api';
import type { RuntimeMachine } from '../../src/app/home/runtimes/runtimePairing';

test.use({ trace: 'off', screenshot: 'off', video: 'off' });

const path = '/home/runtimes';
// Existing API records can still be shared. Editing a name must leave that field alone.
type MachineRecord = RuntimeMachine & { shared: boolean };
const desk: MachineRecord = {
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
  items: MachineRecord[] = [],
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
      expect(request.postDataJSON()).toEqual({ name: 'Office' });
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
      expect(body).toEqual({ name: 'Team Linux' });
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
  await page.getByTestId('runtime-add').click();
  await page.getByText('Advanced Settings', { exact: true }).click();
  await page.getByRole('button', { name: 'Use a one-time code' }).click();
  const form = page.getByRole('dialog', { name: 'Pair runtime' });
  await form.getByLabel('Name', { exact: true }).fill('Office');
  return form;
}

test('pairing stays private and survives a pending inventory refresh before redemption', async ({
  page,
  context,
}) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  const machines: MachineRecord[] = [];
  const { operations, headers } = await openPanel(page, machines);
  const form = await openForm(page);
  const generate = form.getByRole('button', { name: 'Generate command' });
  const endpoint = form.getByLabel('Core URL');
  await expect(endpoint).toHaveValue(new URL(page.url()).origin);
  await expect(form.getByRole('switch')).toHaveCount(0);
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
  await expect(row).not.toContainText('1.2.3');
  await row.getByRole('button', { name: 'Actions for Office' }).click();
  await page.getByRole('menuitem', { name: 'Connection details' }).click();
  const details = page.getByRole('dialog', { name: 'Connection details' });
  await expect(details).toContainText('1.2.3');
  await expect(details).toContainText(desk.runtime_id);
  await expect(details).not.toContainText('lbp_');
  await page.keyboard.press('Escape');
  await expect(details).toHaveCount(0);
  await expect(row).toContainText('Installed, not authorized');
  await expect(row).not.toContainText('lbctl runtime trust');
  await expect(row).toContainText('Adapter missing');
  await expect(
    row.getByRole('link', { name: 'Create agent · OpenCode' }),
  ).toBeVisible();
  await expect(row).not.toContainText('Not detected');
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

test('renaming preserves an existing shared machine and disconnect still reviews its bindings', async ({
  page,
}) => {
  const machines: MachineRecord[] = [
    {
      ...desk,
      shared: true,
      online: false,
      status: 'offline',
      agents: [{ uuid: 'assistant', name: 'Review assistant' }],
      pipelines: [{ uuid: 'chat', name: 'Team chat' }],
      active_runs: 1,
    },
  ];
  const { operations } = await openPanel(page, machines);
  const item = page.getByRole('article', { name: desk.name });
  await expect(item).toContainText('Offline');
  await expect(item.getByText('Shared', { exact: true })).toHaveCount(0);
  await expect(item).not.toContainText('lbctl runtime connect');
  await expect(item.getByRole('link', { name: /Create agent/ })).toHaveCount(0);
  await expect(item).not.toContainText('Review assistant');
  await expect(item.getByRole('button')).toHaveCount(1);
  await item.getByRole('button', { name: 'Actions for My desk' }).click();
  await expect(page.getByRole('menuitem')).toHaveText([
    'Edit',
    'Connection details',
    'Disconnect',
  ]);
  await page.getByRole('menuitem', { name: 'Edit' }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Name', { exact: true }).fill('Team Linux');
  await expect(dialog.getByRole('switch')).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Save' }).click();
  const shared = page.getByRole('article', { name: 'Team Linux' });
  const actions = shared.getByRole('button', {
    name: 'Actions for Team Linux',
  });
  await expect(shared).toBeVisible();
  expect(machines[0].shared).toBe(true);
  await actions.click();
  await page.getByRole('menuitem', { name: 'Disconnect' }).click();
  await expect(dialog).toContainText('Disconnect Team Linux?');
  await expect(dialog).toContainText('Active runs 1');
  await expect(
    dialog.getByRole('link', { name: 'Review assistant' }),
  ).toHaveAttribute('href', '/home/agents?id=assistant');
  await expect(dialog.getByRole('link', { name: 'Team chat' })).toHaveAttribute(
    'href',
    '/home/pipelines?id=chat',
  );
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  expect(operations).toEqual(['PATCH /api/v1/runtimes/rt-machine1']);
  await actions.click();
  await page.getByRole('menuitem', { name: 'Disconnect' }).click();
  await dialog.getByRole('button', { name: 'Disconnect' }).click();
  await expect(shared).toContainText('Disconnected');
  await actions.click();
  await expect(page.getByRole('menuitem')).toHaveText(['Connection details']);
  expect(operations).toEqual([
    'PATCH /api/v1/runtimes/rt-machine1',
    'DELETE /api/v1/runtimes/rt-machine1',
  ]);
});

test('the menu keeps details read-only and sends no command for an inspected or cancelled host', async ({
  page,
}) => {
  await page.setViewportSize({ width: 375, height: 760 });
  const { operations } = await openPanel(page, [
    {
      ...desk,
      runtime_id: 'rt-' + 'b'.repeat(60),
      name: 'Shared desk',
      shared: true,
      mine: false,
      manageable: true,
      online: false,
      status: 'offline',
      agents: [{ uuid: 'writer', name: 'Writer' }],
      pipelines: [{ uuid: 'sales', name: 'Sales' }],
    },
  ]);
  const card = page.getByRole('article', { name: 'Shared desk' });
  await expect(card).not.toContainText('Last connected');
  await expect(card).not.toContainText('Writer');
  const trigger = card.getByRole('button', { name: 'Actions for Shared desk' });
  await trigger.focus();
  await trigger.press('ArrowDown');
  await expect(page.getByRole('menuitem')).toHaveText([
    'Connection details',
    'Disconnect',
  ]);
  await page.keyboard.press('Enter');
  const details = page.getByRole('dialog', { name: 'Connection details' });
  await expect(details).toContainText('Last connected');
  await expect(details.getByText('Visibility', { exact: true })).toHaveCount(0);
  await expect(details.getByText('Shared', { exact: true })).toHaveCount(0);
  await expect(details).toContainText('2026');
  await expect(details).toContainText('Offline');
  await expect(details.getByRole('link', { name: 'Writer' })).toHaveAttribute(
    'href',
    '/home/agents?id=writer',
  );
  await expect(details.getByRole('link', { name: 'Sales' })).toHaveAttribute(
    'href',
    '/home/pipelines?id=sales',
  );
  expect(await details.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(
    true,
  );
  await page.keyboard.press('Escape');
  await expect(details).toHaveCount(0);
  await trigger.click();
  await page.getByRole('menuitem', { name: 'Disconnect' }).click();
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  expect(operations).toEqual([]);
});

test('a pending connection can only be inspected or cancelled', async ({
  page,
}) => {
  const { operations } = await openPanel(page, [
    { ...desk, status: 'pending', online: false },
  ]);
  await page.getByRole('button', { name: 'Actions for My desk' }).click();
  await expect(page.getByRole('menuitem')).toHaveText([
    'Connection details',
    'Cancel pairing',
  ]);
  await page.getByRole('menuitem', { name: 'Cancel pairing' }).click();
  const dialog = page.getByRole('dialog');
  expect(operations).toEqual([]);
  await dialog.getByRole('button', { name: 'Cancel pairing' }).click();
  await expect(dialog).toHaveCount(0);
  expect(operations).toEqual(['DELETE /api/v1/runtimes/pair/rt-machine1']);
});

test('Antigravity and Gemini CLI have independent grants and Agent links', async ({
  page,
}) => {
  await openPanel(page, [
    {
      ...desk,
      detected: ['gemini', 'antigravity'],
      harnesses: ['gemini', 'antigravity'],
    },
    {
      ...desk,
      runtime_id: 'rt-machine2',
      name: 'Laptop',
      detected: ['gemini', 'antigravity'],
      harnesses: ['gemini'],
    },
  ]);
  const card = page.getByRole('article', { name: desk.name });
  for (const [label, id] of [
    ['Antigravity', 'antigravity'],
    ['Gemini CLI', 'gemini'],
  ]) {
    await expect(
      card.getByRole('link', { name: 'Create agent · ' + label }),
    ).toHaveAttribute(
      'href',
      '/home/agents?id=new&runner=' +
        encodeURIComponent('runtime:' + desk.runtime_id + '/' + id),
    );
  }
  const laptop = page.getByRole('article', { name: 'Laptop' });
  await expect(laptop).toContainText('Antigravity');
  await expect(laptop.getByRole('link', { name: /Antigravity/ })).toHaveCount(
    0,
  );
  await expect(laptop.getByRole('link', { name: /Gemini CLI/ })).toBeVisible();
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
  await card.getByRole('button', { name: 'Actions for Team server' }).click();
  await expect(page.getByRole('menuitem')).toHaveText(['Connection details']);
  await page.keyboard.press('Escape');
  await card.getByRole('link', { name: /Create agent · OpenCode/ }).click();
  const form = page.locator('#agent-create-form');
  await expect(form.getByRole('combobox')).toContainText(label.en_US);
  await expect(form).not.toContainText('Messages, attachments');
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
  await expect(local.getByRole('listitem')).toHaveCount(0);
  await local.getByRole('button', { name: 'Actions for Core' }).click();
  await expect(page.getByRole('menuitem')).toHaveText(['Connection details']);
  await page.getByRole('menuitem').click();
  const details = page.getByRole('dialog', { name: 'Connection details' });
  await expect(details).toContainText('Core');
  await expect(details).toContainText('local');
  await expect(
    details.getByRole('button', { name: /Edit|Disconnect/ }),
  ).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(
    page.getByRole('button', {
      name: /Add runtime|Connect computer|Pair runtime|Disconnect/,
    }),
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
  await expect(page.getByText(/Messages, attachments/)).toHaveCount(0);
  await page.getByRole('radio', { name: 'Chat', exact: true }).click();
  await expect(apply).toBeDisabled();
  await expect(select).toBeVisible();
});

test.describe('macOS setup', () => {
  test.use({ userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)' });
  test('the sidebar leads to one command with no credential and no pairing request', async ({
    page,
    context,
  }) => {
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);
    const { operations } = await openPanel(page);
    const add = page.getByRole('button', { name: 'Add runtime' });
    await expect(page.getByTestId('runtime-empty')).toHaveText(
      'No runtimes yet',
    );
    await expect(page.getByTestId('runtime-setup-command')).toHaveCount(0);
    await add.click();
    await expect(page.getByTestId('runtime-empty')).toHaveCount(0);
    await expect(page.locator('[data-sidebar-guide="runtimes"]')).toHaveCount(
      1,
    );
    await expect(
      page.locator(
        '[data-sidebar-guide="runtimes"] + [data-sidebar-guide="models"]',
      ),
    ).toBeVisible();
    const command = page.getByTestId('runtime-setup-command');
    const alternate = page.getByTestId('runtime-headless-command');
    const disclosure = page.getByTestId('runtime-headless');
    const endpoint = new URL(page.url()).origin;
    const repo =
      'https://raw.githubusercontent.com/langbot-app/langbot-cli/main/';
    const unix =
      'curl -fsSL ' +
      repo +
      'install.sh | sh -s -- --setup --endpoint ' +
      endpoint;
    const windows =
      '& ([scriptblock]::Create((irm ' +
      repo +
      'install.ps1))) --setup --endpoint ' +
      endpoint;
    const platform = page.getByRole('combobox', { name: 'Operating system' });

    async function checkCopy(kind: 'setup' | 'headless', expected: string) {
      await page.getByTestId('runtime-copy-' + kind).click();
      await expect
        .poll(() => page.evaluate(() => navigator.clipboard.readText()))
        .toBe(expected);
    }

    async function checkWrap(width: number, expected: string) {
      await page.setViewportSize({ width, height: 850 });
      const actual = await command.evaluate((code) => {
        const parts = [...code.querySelectorAll('span')].map((part) => {
          const range = document.createRange();
          range.selectNodeContents(part);
          return {
            word: part.textContent ?? '',
            lines: range.getClientRects().length,
          };
        });
        return {
          command: code.textContent,
          overflow: code.scrollWidth > code.clientWidth + 1,
          wrapped: parts
            .filter((part) => part.lines > 1)
            .map((part) => part.word),
        };
      });
      expect(actual.command).toBe(expected);
      expect(actual.overflow).toBe(false);
      if (width === 1440) expect(actual.wrapped).toEqual([]);
      else {
        expect(actual.wrapped.length).toBeGreaterThan(0);
        expect(
          actual.wrapped.every((part) => part.startsWith('https://')),
        ).toBe(true);
      }
    }

    await expect(platform).toHaveValue('unix');
    await expect(platform.locator('option')).toHaveText([
      'macOS / Linux',
      'Windows · PowerShell',
    ]);
    await expect(page.locator('#runtime-setup').getByRole('tab')).toHaveCount(
      0,
    );
    await checkWrap(1440, unix);
    await checkWrap(375, unix);
    await expect(alternate).toBeHidden();
    await checkCopy('setup', unix);
    await disclosure.click();
    await expect(alternate).toBeVisible();
    await expect(alternate).toHaveText(unix + ' --no-browser');
    await expect(command).toHaveText(unix);
    await checkCopy('headless', unix + ' --no-browser');
    await checkCopy('setup', unix);
    await platform.selectOption('windows');
    await checkWrap(375, windows);
    await checkWrap(1440, windows);
    await checkCopy('setup', windows);
    await expect(alternate).toHaveText(windows + ' --no-browser');
    await checkCopy('headless', windows + ' --no-browser');
    await disclosure.click();
    await expect(alternate).toBeHidden();
    await expect(command).toHaveText(windows);
    await platform.selectOption('unix');
    await expect(command).toHaveText(unix);
    await page.getByText('Advanced Settings', { exact: true }).click();
    await page.getByRole('switch', { name: 'Run in foreground only' }).click();
    await expect(command).toHaveText(unix + ' --foreground');
    await disclosure.click();
    await expect(alternate).toHaveText(unix + ' --no-browser --foreground');
    await page.getByLabel('Core URL').fill('https://localhost/unsafe;cmd');
    await expect(command).toHaveCount(0);
    await expect(alternate).toHaveCount(0);
    expect(operations).toEqual([]);
  });
});

test.describe('Windows setup', () => {
  test.use({ userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)' });
  test('the install command shares a page with existing computers', async ({
    page,
  }) => {
    const { operations } = await openPanel(page, [desk]);
    const platform = page.getByTestId('runtime-platform');
    const command = page.getByTestId('runtime-setup-command');
    const computer = page.getByRole('article', { name: desk.name });
    await expect(computer).toBeVisible();
    await expect(command).toHaveCount(0);
    const toggle = page.getByTestId('runtime-add');
    await expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-expanded', 'true');
    await expect(platform).toHaveValue('windows');
    await expect(command).toContainText('install.ps1');
    await expect(command.getByText('--endpoint', { exact: true })).toHaveCSS(
      'white-space',
      'nowrap',
    );
    await expect(page.getByTestId('runtime-headless-command')).toBeHidden();
    await platform.selectOption('unix');
    await expect(command).toContainText('install.sh');
    await expect(computer).toBeVisible();
    await toggle.click();
    await expect(command).toHaveCount(0);
    await expect(computer).toBeVisible();
    await expect(page).toHaveURL(/\/home\/runtimes$/);
    expect(operations).toEqual([]);
  });
});

test('only a newly connected personal runtime closes setup and restores the list', async ({
  page,
}) => {
  const items: MachineRecord[] = [
    { ...desk, online: false, status: 'offline' },
  ];
  const { operations } = await openPanel(page, items);
  const toggle = page.getByTestId('runtime-add');
  const panel = page.locator('#runtime-setup');
  const refresh = page
    .locator('header')
    .filter({ has: page.getByRole('heading', { name: 'Runtimes' }) })
    .getByRole('button', { name: 'Refresh', exact: true });
  await expect(page.getByRole('article', { name: desk.name })).toContainText(
    'Offline',
  );
  await toggle.click();
  await page.getByTestId('runtime-platform').selectOption('unix');
  await page.getByTestId('runtime-headless').click();
  await page.getByText('Advanced Settings', { exact: true }).click();
  await page.getByLabel('Core URL').fill('https://work.example');
  items[0] = { ...desk };
  items.push({
    ...desk,
    runtime_id: 'rt-shared',
    name: 'Team',
    mine: false,
    shared: true,
    manageable: false,
  });
  items.push({
    ...desk,
    runtime_id: 'rt-pending',
    name: 'Pending',
    status: 'pending',
    online: false,
  });
  await refresh.click();
  await expect(page.getByRole('article', { name: 'Pending' })).toContainText(
    'Awaiting pairing',
  );
  await expect(page.getByRole('article', { name: desk.name })).toContainText(
    'Online',
  );
  await expect(page.getByRole('article', { name: 'Team' })).toContainText(
    'Online',
  );
  await expect(panel).toBeVisible();
  await expect(page.getByTestId('runtime-headless-command')).toBeVisible();
  await expect(page.getByTestId('runtime-headless-command')).toContainText(
    'install.sh | sh -s -- --setup --endpoint https://work.example --no-browser',
  );
  await expect(page.getByLabel('Core URL')).toHaveValue('https://work.example');
  items[2] = { ...desk, runtime_id: 'rt-pending', name: 'New desktop' };
  // Wait for the same automatic refresh used after approving in another tab.
  await expect(
    page.getByRole('article', { name: 'New desktop' }),
  ).toContainText('Online', { timeout: 10000 });
  await expect(panel).toHaveCount(0);
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  expect(operations).toEqual([]);
});

test('a disconnected runtime keeps its programs and offers creation again on reconnect', async ({
  page,
}) => {
  const items: MachineRecord[] = [{ ...desk }];
  const { operations } = await openPanel(page, items);
  const card = page.getByRole('article', { name: desk.name });
  const status = card.getByRole('status');
  const create = card.getByRole('link', { name: /Create agent · OpenCode/ });
  await expect(status).toHaveText('Online');
  await expect(card.getByText('Personal', { exact: true })).toHaveCount(0);
  await expect(create).toBeVisible();

  // Returning to a visible tab refreshes the connection without reloading.
  const check = () =>
    page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  items[0] = { ...desk, online: false, status: 'offline' };
  await check();
  await expect(status).toHaveText('Offline');
  await expect(card.getByText('OpenCode', { exact: true })).toBeVisible();
  await expect(create).toHaveCount(0);

  items[0] = { ...desk };
  await check();
  await expect(status).toHaveText('Online');
  await expect(create).toBeVisible();
  expect(operations).toEqual([]);
});

test('newly available programs appear on refresh without reconnecting the machine', async ({
  page,
}) => {
  const items = [
    {
      ...desk,
      harnesses: ['opencode'],
      detected: ['opencode'],
      missing_adapters: [],
    },
  ];
  const { operations } = await openPanel(page, items);
  const item = page.getByRole('article', { name: desk.name });
  await expect(item.getByText('Codex')).toHaveCount(0);
  items[0].harnesses.push('codex');
  items[0].detected.push('codex');
  await page
    .locator('header')
    .filter({ has: page.getByRole('heading', { name: 'Runtimes' }) })
    .getByRole('button', { name: 'Refresh', exact: true })
    .click();
  await expect(
    item.getByRole('link', { name: 'Create agent · Codex' }),
  ).toHaveAttribute(
    'href',
    '/home/agents?id=new&runner=' +
      encodeURIComponent('runtime:' + desk.runtime_id + '/codex'),
  );
  expect(operations).toEqual([]);
});

const challenge = 'x'.repeat(32);
const activation = path + '/activate#' + challenge;

async function activationRoutes(page: Page, ttl = 300) {
  const approvals: object[] = [];
  const requests: string[] = [];
  await page.route('**/api/v1/runtimes/device/*', (route) => {
    const request = route.request();
    const target = new URL(request.url()).pathname.split('/').at(-1);
    const workspace = request.headers()['x-workspace-id'];
    requests.push(workspace + '/' + target);
    expect(request.method()).toBe('POST');
    expect(request.url()).not.toContain(challenge);
    const body = request.postDataJSON();
    if (target === 'inspect') {
      expect(body).toEqual({ user_code: challenge });
      return route.fulfill({
        json: {
          code: 0,
          data: {
            name: 'Studio PC',
            display_code: '3ABC-42D8',
            expires_in: ttl,
          },
        },
      });
    }
    expect(target).toBe('confirm');
    approvals.push(body);
    return route.fulfill({
      json: { code: 0, data: { status: body.approve ? 'approved' : 'denied' } },
    });
  });
  return { approvals, requests };
}

test('one machine approval survives sign-in and explicit workspace choice', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    storage: { langbot_sidebar_guide_v1: '1' },
    workspaces: [
      makeWorkspaceEntry('alpha', 'Alpha', 'local'),
      makeWorkspaceEntry('beta', 'Beta', 'local'),
    ],
  });
  await page.route('**/api/v1/workspaces/bootstrap', (route) =>
    route.request().headers().authorization
      ? route.fallback()
      : route.fulfill({ status: 401, json: { code: 401, msg: 'Sign in' } }),
  );
  const { approvals, requests } = await activationRoutes(page);
  await page.goto(activation);
  await expect(page).toHaveURL(/\/login$/);
  await page.getByPlaceholder('Enter email address').fill('admin@example.com');
  await page.getByPlaceholder('Enter password').fill('password');
  await page.getByRole('button', { name: 'Login with password' }).click();
  await expect(page).toHaveURL(/\/workspaces\/select/);
  expect(page.url()).not.toContain(challenge);
  await page.getByRole('button', { name: /Beta/ }).click();
  await expect(page.getByTestId('runtime-display-code')).toHaveText(
    '3ABC-42D8',
  );
  expect(
    await page.evaluate(
      (code) =>
        [localStorage, sessionStorage].some((s) =>
          JSON.stringify(s).includes(code),
        ),
      challenge,
    ),
  ).toBe(false);
  await expect(page.getByTestId('sidebar-guide')).toHaveCount(0);
  await expect(page.getByRole('switch')).toHaveCount(0);
  await expect(page.getByRole('checkbox')).toHaveCount(0);
  await expect(page.getByTestId('runtime-confirm')).toHaveAccessibleName(
    'Connect and enable local programs',
  );
  await page.getByTestId('runtime-confirm').click();
  await expect(page.getByTestId('runtime-result')).toContainText(
    'Connection approved',
  );
  expect(page.url()).not.toContain(challenge);
  expect(requests.every((request) => request.startsWith('beta/'))).toBeTruthy();
  expect(approvals).toEqual([
    {
      user_code: challenge,
      approve: true,
    },
  ]);
  await page.getByTestId('runtime-open').click();
  await expect(page.getByTestId('sidebar-guide')).toContainText('Step 2 of 8');
});

test('declining on mobile sends only the challenge and decision', async ({
  page,
}) => {
  await page.setViewportSize({ width: 375, height: 760 });
  await installLangBotApiMocks(page, { authenticated: true });
  const { approvals } = await activationRoutes(page);
  await page.goto(activation);
  await expect(page.getByTestId('runtime-deny')).toBeVisible();
  await expect(page.getByRole('switch')).toHaveCount(0);
  await page.getByTestId('runtime-deny').click();
  await expect(page.getByTestId('runtime-result')).toContainText('declined');
  expect(approvals).toEqual([{ user_code: challenge, approve: false }]);
});

test('invalid and expired links cannot connect a machine', async ({ page }) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const { approvals, requests } = await activationRoutes(page, 1);
  await page.goto(path + '/activate#invalid');
  await expect(page.getByTestId('runtime-result')).toContainText('unavailable');
  expect(requests).toEqual([]);
  await page.goto(activation);
  await expect(page.getByTestId('runtime-confirm')).toBeVisible();
  await expect(page.getByTestId('runtime-result')).toContainText('unavailable');
  await expect(page.getByTestId('runtime-confirm')).toHaveCount(0);
  expect(approvals).toEqual([]);
});

test('viewers cannot inspect or approve a computer', async ({ page }) => {
  const member = makeWorkspaceEntry('read-only', 'View', 'local');
  member.permissions = ['resource.view', 'workspace.view'];
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [member],
  });
  const { requests } = await activationRoutes(page);
  await page.goto(activation);
  await expect(page.getByText(/No permission to connect/)).toBeVisible();
  await expect(page.getByTestId('runtime-confirm')).toHaveCount(0);
  expect(requests).toEqual([]);
});
