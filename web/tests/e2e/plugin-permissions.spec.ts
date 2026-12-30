import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

type Permission = {
  id: string;
  category: 'workspace_operations' | 'capabilities';
  required_permissions: string[];
  risk: 'read' | 'write' | 'dangerous';
  granted: boolean;
  grantable: boolean;
};

async function mockPermissions(
  page: Page,
  options: {
    compatibility?: boolean;
    canManage?: boolean;
    upgrade?: boolean;
    blocked?: boolean;
    apiKey?: boolean;
  } = {},
) {
  await installLangBotApiMocks(page, { authenticated: true });
  const permissions: Permission[] = options.compatibility
    ? [
        'langbot.info',
        'bot.read',
        'bot.message.send',
        'bot.platform_api',
        'models.read',
        'models.invoke',
        'storage.plugin',
        'storage.workspace',
        'knowledge.read',
        'knowledge.vector',
        'config.read',
        'plugin_tools',
        'mcp',
        'sandbox',
        'plugin.read',
      ].map((id) => ({
        id,
        category: 'capabilities',
        required_permissions: ['resource.manage'],
        risk: id === 'sandbox' ? 'dangerous' : 'write',
        granted: false,
        grantable: !options.blocked,
      }))
    : [
        {
          id: 'stats.basic',
          category: 'workspace_operations',
          required_permissions: ['resource.view'],
          risk: 'read',
          granted: !!options.upgrade,
          grantable: true,
        },
        {
          id: 'bot.message.send',
          category: 'capabilities',
          required_permissions: ['runtime.operate'],
          risk: 'write',
          granted: false,
          grantable: true,
        },
        {
          id: 'sandbox',
          category: 'capabilities',
          required_permissions: ['resource.manage'],
          risk: 'dangerous',
          granted: false,
          grantable: !options.blocked,
        },
      ];
  const state = {
    installation_uuid: 'permission-fixture',
    compatibility_mode: !!options.compatibility,
    pending_confirmation: true,
    enabled: false,
    can_manage: options.canManage ?? true,
    can_confirm: (options.canManage ?? true) && !options.apiKey,
    grants: {
      workspace_operations: options.upgrade
        ? ['stats.basic']
        : ([] as string[]),
      capabilities: [] as string[],
    },
    permissions,
  };
  if (options.apiKey) for (const item of permissions) item.grantable = false;
  const plugin = () => ({
    enabled: state.enabled,
    permission_status: {
      compatibility_mode: state.compatibility_mode,
      pending_confirmation: state.pending_confirmation,
    },
    install_source: 'marketplace',
    install_info: {},
    debug: false,
    components: [],
    manifest: {
      manifest: {
        metadata: {
          author: 'qa',
          name: 'permissions',
          version: options.upgrade ? '2.0.0' : '1.0.0',
          label: { en_US: 'Permission fixture' },
          description: { en_US: 'Permission contract fixture' },
        },
        spec: { config: [] },
      },
    },
  });
  await page.route('**/api/v1/plugins', (route) =>
    route.fulfill({ json: { code: 0, data: { plugins: [plugin()] } } }),
  );
  await page.route('**/api/v1/extensions', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: { extensions: [{ type: 'plugin', plugin: plugin() }] },
      },
    }),
  );
  await page.route('**/api/v1/plugins/qa/permissions', (route) =>
    route.fulfill({ json: { code: 0, data: { plugin: plugin() } } }),
  );
  const writes: {
    confirm: boolean;
    workspace_operations: string[];
    capabilities: string[];
  }[] = [];
  await page.route(
    '**/api/v1/plugins/qa/permissions/permissions',
    async (route) => {
      if (route.request().method() === 'PUT') {
        const body = route.request().postDataJSON();
        writes.push(body);
        state.grants = {
          workspace_operations: body.workspace_operations,
          capabilities: body.capabilities,
        };
        for (const item of permissions)
          item.granted = state.grants[item.category].includes(item.id);
        if (body.confirm) {
          state.pending_confirmation = false;
          state.enabled = true;
        }
      }
      await route.fulfill({ json: { code: 0, data: state } });
    },
  );
  return { writes, state };
}

async function openPermissions(page: Page) {
  await page.getByRole('button', { name: /^Plugin permissions/ }).click();
}

function permission(page: Page, id: string) {
  // Rows are named by label, ID and an optional requirement hint.
  return page.getByRole('checkbox', {
    name: new RegExp(`(^|\\s)${id.replace(/\./g, '\\.')}(\\s|$)`),
  });
}

test('strict installation supports partial grants and a second confirmation', async ({
  page,
}, testInfo) => {
  const { writes } = await mockPermissions(page);
  await page.goto('/home/extensions');
  const review = page.getByRole('region', {
    name: 'Permission confirmation required',
  });
  await expect(review).toBeVisible();
  await expect(
    review.getByText('qa/permissions', { exact: true }),
  ).toBeVisible();
  await review
    .getByRole('button', { name: 'Review permissions', exact: true })
    .click();
  await expect(page).toHaveURL(/id=qa%2Fpermissions/);
  await expect(page.getByText('Needs approval', { exact: true })).toBeVisible();
  // The installed card goes straight to the requested permission list.
  // Capabilities and workspace operations are separate, searchable tabs.
  await expect(permission(page, 'sandbox')).toBeChecked();
  await page.getByPlaceholder('Search by name or ID…').fill('sandbox');
  await expect(page.locator('li[data-permission-id]')).toHaveCount(1);
  await permission(page, 'sandbox').uncheck();
  await page.getByPlaceholder('Search by name or ID…').fill('');
  await page.getByRole('button', { name: 'Grant', exact: true }).last().click();
  expect(writes).toHaveLength(0);
  const dialog = page.getByRole('dialog');
  await expect(
    dialog.getByText('bot.message.send', { exact: true }),
  ).toBeVisible();
  await expect(dialog.getByText('sandbox', { exact: true })).toHaveCount(0);
  await page.screenshot({
    path: testInfo.outputPath('strict-confirmation.png'),
    fullPage: true,
  });
  await dialog.getByRole('button', { name: 'Grant 2', exact: true }).click();
  await expect
    .poll(() => writes)
    .toEqual([
      {
        confirm: true,
        workspace_operations: ['stats.basic'],
        capabilities: ['bot.message.send'],
      },
    ]);
  await expect(page.getByText('2 of 3 granted', { exact: true })).toBeVisible();
  await page.goto('/home/extensions');
  await expect(review).toHaveCount(0);
});

test('compatibility confirmation grants all 15 capabilities and keeps its warning after revocation', async ({
  page,
}, testInfo) => {
  const { writes } = await mockPermissions(page, { compatibility: true });
  await page.goto('/home/extensions');
  await expect(
    page.getByText('Undeclared permissions', { exact: true }),
  ).toBeVisible();
  await expect(page.getByTestId('plugin-permission-pending')).toBeVisible();
  await page.goto('/home/extensions?id=qa%2Fpermissions');
  await openPermissions(page);
  await expect(
    page.getByText(/doesn't declare the permissions it needs/),
  ).toBeVisible();
  const rows = page.locator('li[data-permission-id]');
  await expect(rows).toHaveCount(15);
  await expect(rows.first().getByRole('checkbox')).toBeDisabled();
  await page
    .getByRole('button', { name: 'Grant', exact: true })
    .first()
    .click();
  await page
    .getByRole('dialog')
    .getByRole('button', { name: 'Grant 15', exact: true })
    .click();
  await expect.poll(() => writes.length).toBe(1);
  expect(writes[0].capabilities).toHaveLength(15);
  expect(writes[0].workspace_operations).toEqual([]);
  // Removing a grant needs no confirmation.
  await permission(page, 'bot.message.send').uncheck();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => writes.length).toBe(2);
  expect(writes[1].confirm).toBe(false);
  expect(writes[1].capabilities).toHaveLength(14);
  expect(writes[1].capabilities).not.toContain('bot.message.send');
  await expect(permission(page, 'bot.message.send')).not.toBeChecked();
  await expect(
    page.getByText(/doesn't declare the permissions it needs/),
  ).toBeVisible();
  await page.screenshot({
    path: testInfo.outputPath('compatibility-revoked.png'),
    fullPage: true,
  });
  await page.goto('/home/extensions');
  await expect(page.getByTestId('plugin-permission-pending')).toHaveCount(0);
  await expect(
    page.getByText('Undeclared permissions', { exact: true }),
  ).toHaveCount(0);
  await page.goto('/home/extensions?id=qa%2Fpermissions');
  await openPermissions(page);
  await expect(
    page.getByText('14 of 15 granted', { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText(/doesn't declare the permissions it needs/),
  ).toBeVisible();
});

test('upgrade preserves existing grants and confirms newly declared permissions', async ({
  page,
}) => {
  const { writes } = await mockPermissions(page, { upgrade: true });
  await page.goto('/home/extensions?id=qa%2Fpermissions');
  await expect(page.getByText('Needs approval', { exact: true })).toBeVisible();
  await openPermissions(page);
  await page.getByRole('button', { name: /^Workspace operations/ }).click();
  await expect(permission(page, 'stats.basic')).toBeChecked();
  await page
    .getByRole('button', { name: 'Grant', exact: true })
    .first()
    .click();
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByText('sandbox', { exact: true })).toBeVisible();
  // Only the newly declared permissions are listed for confirmation.
  await expect(dialog.getByText('stats.basic', { exact: true })).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Grant 2', exact: true }).click();
  await expect.poll(() => writes.length).toBe(1);
  expect(writes[0]).toEqual({
    confirm: true,
    workspace_operations: ['stats.basic'],
    capabilities: ['bot.message.send', 'sandbox'],
  });
});

for (const principal of ['API key', 'missing resource.manage']) {
  test(`${principal} cannot confirm plugin grants`, async ({
    page,
  }, testInfo) => {
    const { writes } = await mockPermissions(page, {
      canManage: principal === 'API key',
      apiKey: principal === 'API key',
      upgrade: true,
    });
    await page.goto('/home/extensions?id=qa%2Fpermissions');
    await expect(
      page.getByRole('button', { name: 'Grant', exact: true }),
    ).toHaveCount(0);
    await openPermissions(page);
    await page.getByRole('button', { name: /^Workspace operations/ }).click();
    const granted = permission(page, 'stats.basic');
    await expect(granted).toBeChecked();
    if (principal === 'API key') await expect(granted).toBeEnabled();
    else await expect(granted).toBeDisabled();
    await page.getByRole('button', { name: /^Plugin capabilities/ }).click();
    await expect(permission(page, 'sandbox')).toBeDisabled();
    await expect(
      page.getByText(/Managing plugin permissions requires resource.manage/),
    ).toBeVisible();
    expect(writes).toEqual([]);
    await page.screenshot({
      path: testInfo.outputPath('permission-denied.png'),
      fullPage: true,
    });
    if (principal === 'API key') {
      // API keys may still revoke an existing grant.
      await page.getByRole('button', { name: /^Workspace operations/ }).click();
      await granted.uncheck();
      await page.getByRole('button', { name: 'Save', exact: true }).click();
      await expect
        .poll(() => writes)
        .toEqual([
          { confirm: false, workspace_operations: [], capabilities: [] },
        ]);
    }
  });
}

test('ungrantable strict permissions are disabled; compatibility cannot partially confirm', async ({
  page,
}) => {
  await mockPermissions(page, { blocked: true });
  await page.goto('/home/extensions?id=qa%2Fpermissions');
  await page
    .getByRole('button', { name: 'Review permissions', exact: true })
    .click();
  await expect(
    page.getByRole('button', { name: 'Grant', exact: true }),
  ).toBeEnabled();
  await expect(permission(page, 'sandbox')).toBeDisabled();
  await expect(permission(page, 'sandbox')).not.toBeChecked();
  await mockPermissions(page, { compatibility: true, blocked: true });
  await page.reload();
  await expect(page.getByText('Needs approval', { exact: true })).toBeVisible();
  await openPermissions(page);
  await expect(
    page.getByRole('button', { name: 'Grant', exact: true }),
  ).toHaveCount(0);
});

test('completed installation remains pending instead of claiming activation', async ({
  page,
}, testInfo) => {
  const { writes } = await mockPermissions(page);
  await page.route('**/api/v1/system/tasks?**', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          tasks: [
            {
              id: 298,
              name: 'plugin-install-marketplace',
              label: 'qa/permissions',
              runtime: { done: true, exception: null },
              task_context: {
                current_action: 'Permission confirmation required',
                metadata: {
                  plugin_name: 'qa/permissions',
                  pending_permission_confirmation: true,
                },
              },
            },
          ],
        },
      },
    }),
  );
  await page.goto('/home/extensions');
  await page.getByRole('button', { name: /Plugin Tasks/ }).click();
  await page.getByText('qa/permissions', { exact: true }).last().click();
  const dialog = page.getByRole('dialog');
  await expect(
    dialog
      .getByText('Permission confirmation required', { exact: true })
      .first(),
  ).toBeVisible();
  await expect(
    dialog.getByText('Installation successful', { exact: true }),
  ).toHaveCount(0);
  await page.screenshot({
    path: testInfo.outputPath('installed-pending.png'),
    fullPage: true,
  });
  // The review is confirmed in place instead of on another page.
  await expect(dialog.getByTestId('install-permission-review')).toBeVisible();
  await expect(
    dialog.getByRole('heading', { name: 'qa/permissions', exact: true }),
  ).toBeVisible();
  await page.setViewportSize({ width: 390, height: 690 });
  const grant = dialog
    .getByRole('button', { name: 'Grant', exact: true })
    .first();
  await grant.click();
  await expect(
    page.getByRole('button', { name: /^Grant \d+$/ }),
  ).toBeInViewport({ ratio: 1 });
  await page.keyboard.press('Escape');
  await expect(grant).toBeFocused();
  expect(writes).toHaveLength(0);
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
});

test('a confirmation that outlasts the default request timeout still succeeds', async ({
  page,
}) => {
  // Confirming builds the plugin environment inside the request; on a slow
  // network this takes longer than the client's 30 s default timeout. The
  // XHR timeout is native, so only a real delay exercises it.
  test.setTimeout(120_000);
  const { writes, state } = await mockPermissions(page);
  await page.route(
    '**/api/v1/plugins/qa/permissions/permissions',
    async (route) => {
      if (route.request().method() !== 'PUT') return route.fallback();
      writes.push(route.request().postDataJSON());
      await new Promise((resolve) => setTimeout(resolve, 32_000));
      state.pending_confirmation = false;
      state.enabled = true;
      await route.fulfill({ json: { code: 0, data: state } });
    },
  );
  await page.goto('/home/extensions');
  await page
    .getByRole('region', { name: 'Permission confirmation required' })
    .getByRole('button', { name: 'Review permissions', exact: true })
    .click();
  await page.getByRole('button', { name: 'Grant', exact: true }).last().click();
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /^Grant \d+$/ })
    .click();
  await expect.poll(() => writes.length).toBe(1);
  await expect(page.getByText('Permissions saved')).toBeVisible({
    timeout: 60_000,
  });
  await expect(page.getByText(/Unable to update permissions/)).toHaveCount(0);
});

test('a failed confirmation shows the backend reason and reloads the saved state', async ({
  page,
}) => {
  const { state } = await mockPermissions(page);
  await page.route(
    '**/api/v1/plugins/qa/permissions/permissions',
    async (route) => {
      if (route.request().method() !== 'PUT') return route.fallback();
      // The grant row was written before plugin activation failed.
      state.pending_confirmation = false;
      state.enabled = true;
      await route.fulfill({
        status: 500,
        json: { code: -1, msg: 'plugin environment build failed', data: null },
      });
    },
  );
  await page.goto('/home/extensions');
  await page
    .getByRole('region', { name: 'Permission confirmation required' })
    .getByRole('button', { name: 'Review permissions', exact: true })
    .click();
  await expect(page.getByText('Needs approval', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Grant', exact: true }).last().click();
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /^Grant \d+$/ })
    .click();
  await expect(page.getByText(/plugin environment build failed/)).toBeVisible();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(page.getByText('Needs approval', { exact: true })).toHaveCount(
    0,
  );
});

test('pending extensions respect filters and wait for approval before querying logs', async ({
  page,
}) => {
  await mockPermissions(page);
  const calls: string[] = [];
  page.on('request', (req) => {
    if (req.url().includes('/qa/permissions/logs?')) calls.push(req.url());
  });
  await page.goto('/home/extensions');
  const region = page.getByRole('region', {
    name: 'Permission confirmation required',
  });
  await expect(region).toBeVisible();
  await expect(page.getByText('qa/permissions', { exact: true })).toHaveCount(
    1,
  );
  await page.getByRole('tab', { name: 'MCP' }).click();
  await expect(region).toHaveCount(0);
  await page.getByRole('tab', { name: 'All' }).click();
  const search = page.getByRole('textbox', {
    name: 'Search installed extensions',
  });
  await search.fill('missing-extension');
  await expect(region).toHaveCount(0);
  await search.fill('qa/permissions');
  await region.getByRole('button', { name: 'Review permissions' }).click();
  await expect(page.getByText('Needs approval', { exact: true })).toBeVisible();
  await expect(page.getByRole('tab', { name: 'Logs' })).toHaveCount(0);
  await expect(permission(page, 'sandbox')).toBeVisible();
  await page.getByRole('tab', { name: 'Configuration' }).click();
  await page
    .getByRole('tabpanel', { name: 'Configuration' })
    .getByRole('button', { name: 'Review permissions', exact: true })
    .click({ timeout: 5000 });
  await expect(permission(page, 'sandbox')).toBeVisible();
  await expect(
    page.getByRole('tab', { name: 'Documentation' }),
  ).toHaveAttribute('aria-selected', 'true');
  expect(calls).toEqual([]);
});

test('a plugin page awaiting permission links to its review before loading assets', async ({
  page,
}) => {
  await mockPermissions(page);
  const plugin = {
    permission_status: { pending_confirmation: true },
    manifest: {
      manifest: {
        metadata: {
          author: 'qa',
          name: 'permissions',
          label: { en_US: 'Permission fixture' },
          version: '1.0.0',
        },
        spec: {
          pages: [
            {
              id: 'overview',
              label: { en_US: 'Overview' },
              path: 'overview.html',
            },
          ],
        },
      },
    },
  };
  await page.route('**/api/v1/plugins', (route) =>
    route.fulfill({ json: { code: 0, data: { plugins: [plugin] } } }),
  );
  await page.goto('/home/plugin-pages?id=qa%2Fpermissions%2Foverview');
  await expect(
    page.getByRole('heading', { name: /Needs approval/ }),
  ).toBeVisible();
  await expect(page.locator('iframe')).toHaveCount(0);
  await page.getByRole('link', { name: 'Review permissions' }).click();
  await expect(permission(page, 'sandbox')).toBeVisible();
});
