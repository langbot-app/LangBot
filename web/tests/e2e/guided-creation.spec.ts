import { test, expect } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

for (const theme of ['dark', 'light'] as const) {
  test(`one content frame and a centered collapsed rail in ${theme} mode`, async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1260, height: 720 });
    await installLangBotApiMocks(page, {
      authenticated: true,
      storage: {
        sidebar_state: 'false',
        'langbot-theme': theme,
        ...(theme === 'light' && {
          langbot_active_workspace_uuid: 'rail-first',
        }),
      },
      ...(theme === 'light' && {
        workspaces: [
          makeWorkspaceEntry('rail-first', 'Workspace One', 'local'),
          makeWorkspaceEntry('rail-second', 'Workspace Two', 'local'),
        ],
      }),
    });
    await page.goto('/home/bots');
    const rail = page.locator('[data-slot=sidebar-inner]');
    const frame = page.locator('[data-slot=sidebar-inset]');
    await expect(rail.getByTestId('sidebar-create-button')).toBeVisible();
    await expect(rail).toHaveCSS('width', '64px');
    await expect(page.locator('[data-slot=sidebar-container]')).toHaveCSS(
      'border-right-width',
      '0px',
    );
    await expect(frame).toHaveCSS('border-left-width', '1px');
    await expect(frame).toHaveCSS('border-top-left-radius', '16px');
    const controls = rail.locator(
      '[data-testid=sidebar-quick-actions] button, [data-sidebar=menu-button]',
    );
    await expect(controls.first()).toBeVisible();
    const geometry = await controls.evaluateAll((els) =>
      els.map((el) => {
        const { x, width, height } = el.getBoundingClientRect();
        const icon = el.firstElementChild!;
        const iconRect = icon.getBoundingClientRect();
        return [x + width / 2, width, height, iconRect.x + iconRect.width / 2];
      }),
    );
    expect(geometry.length).toBeGreaterThanOrEqual(9);
    for (const [center, width, height, iconCenter] of geometry) {
      expect([center, width, height]).toEqual([32, 40, 40]);
      expect(iconCenter).toBeCloseTo(32, 0);
    }
    await page.getByTestId('sidebar-create-button').click();
    await page.locator('[data-create-option="agent"]').click();
    await expect(
      page.locator('[data-processor-kind="pipeline"]'),
    ).toBeVisible();
    await page.locator('[data-slot="sidebar-trigger"]').click();
    await expect(rail).toHaveCSS('width', '256px');
    await expect(frame).toHaveCSS('border-left-width', '1px');
    await page.setViewportSize({ width: 375, height: 700 });
    await expect(frame).toHaveCSS('border-left-width', '0px');
    await expect(frame).toHaveCSS('width', '375px');
  });
}

test('MCP creation validates each step and preserves the URL on Back', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const creations: string[] = [];
  page.on('request', (req) => {
    if (req.method() === 'POST' && req.url().endsWith('/api/v1/mcp/servers'))
      creations.push(req.url());
  });
  await page.goto('/home/mcp?id=new');
  const flow = page.locator('[data-create-flow]');
  await expect(flow.locator('ol')).toHaveAttribute(
    'aria-label',
    /^Step 1 of \d+$/,
  );
  const next = flow.getByRole('button', { name: 'Next', exact: true });
  const url = flow.locator('input[name=url]');
  const name = flow.locator('input[name=name]');
  await next.click();
  await expect(name).toHaveAttribute('aria-invalid', 'true');
  await expect(url).toBeHidden();
  await name.fill('doc-search');
  await name.press('Enter');
  await expect(url).toBeVisible();
  await expect(flow.locator('input[name=timeout]')).toBeHidden();
  await flow.getByRole('button', { name: 'Submit' }).click();
  await expect(url).toHaveAttribute('aria-invalid', 'true');
  await url.fill('https://docs.example.test/mcp');
  await flow.getByRole('button', { name: 'Back' }).click();
  await expect(name).toHaveValue('doc-search');
  await next.click();
  await expect(url).toHaveValue('https://docs.example.test/mcp');
  await flow.locator('summary').click();
  const timeout = flow.locator('input[name=timeout]');
  await timeout.fill('0');
  await flow.locator('summary').click();
  await flow.getByRole('button', { name: 'Submit' }).click();
  await expect(timeout).toBeVisible();
  await expect(timeout).toHaveAttribute('aria-invalid', 'true');
  expect(creations).toEqual([]);
});

test('legacy Skill entry keeps the draft on a narrow screen across both steps', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.setViewportSize({ width: 360, height: 780 });
  await page.goto('/home/skills?id=new');
  const flow = page.locator('[data-create-flow]');
  const next = flow.getByRole('button', { name: 'Next', exact: true });
  await flow.locator('#name').fill('support');
  await flow.locator('#description').fill('Help customers');
  await next.click();
  await flow.locator('#instructions').fill('Confirm the order number.');
  await flow.getByRole('button', { name: 'Back' }).click();
  await expect(flow.locator('#description')).toHaveValue('Help customers');
  await next.click();
  await expect(flow.locator('#instructions')).toHaveValue(
    'Confirm the order number.',
  );
  await expect(flow.getByRole('button', { name: 'Save' })).toBeVisible();
  expect(await flow.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(
    true,
  );
});

test('opening settings preserves the Skill draft and the manual bot history step', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const visitModels = async () => {
    await page.getByRole('button', { name: 'Models', exact: true }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
  };
  await page.goto('/home/skills?action=create');
  await page.locator('#name').fill('docs');
  await visitModels();
  await expect(page.locator('#name')).toHaveValue('docs');
  await page.goto('/home/bots?id=new&manual=1');
  const gallery = page.getByTestId('adapter-gallery');
  await gallery.getByRole('button', { name: /Playwright Adapter/ }).click();
  const name = page.locator('input[name=name]');
  await name.fill('Product docs');
  await visitModels();
  await expect(name).toHaveValue('Product docs');
  await page
    .locator('[data-create-flow]')
    .getByRole('button', { name: 'Back', exact: true })
    .click();
  await expect(gallery).toBeVisible();
  await expect(page.getByRole('dialog')).toBeHidden();
});

test('the marketplace uses the same MCP steps and keeps advanced fields after going back', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/home/add-extension');
  await page.getByRole('button', { name: 'Manual Add', exact: true }).click();
  await page.getByRole('button', { name: /Add MCP Server/ }).click();
  const flow = page.locator('[data-create-flow]');
  const next = flow.getByRole('button', { name: 'Next', exact: true });
  await flow.locator('input[name=name]').fill('documentation');
  await next.click();
  await flow.locator('input[name=url]').fill('https://example.test/mcp');
  await flow.locator('summary').click();
  const timeout = flow.locator('input[name=timeout]');
  await timeout.fill('40');
  await flow.getByRole('button', { name: 'Back' }).click();
  await next.click();
  await expect(timeout).toHaveValue('40');
  expect(await flow.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(
    true,
  );
});

test('a slot used by another tab prevents creating a Skill and keeps the draft', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.route('**/api/v1/system/info', async (route) => {
    await route.fulfill({
      json: {
        code: 0,
        data: {
          version: 'test',
          edition: 'community',
          wizard_status: 'completed',
          enable_marketplace: true,
          limitation: { max_extensions: 1 },
        },
      },
    });
  });
  await page.goto('/home/skills?action=create');
  await page.locator('#name').fill('support');
  await page.locator('#description').fill('Help customers');
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await page.locator('#instructions').fill('Confirm the order number.');
  await page.route('**/api/v1/mcp/servers', (route) =>
    route.fulfill({
      json: { code: 0, data: { servers: [{ name: 'new-server' }] } },
    }),
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.getByText(/Maximum number of extensions/)).toBeVisible();
  await expect(page.locator('#instructions')).toHaveValue(
    'Confirm the order number.',
  );
  await page.unroute('**/api/v1/mcp/servers');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page).toHaveURL(/skills\?id=support/);
});
