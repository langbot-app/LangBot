import { expect, test } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

test('installed extension controls fit the content area and keep the group preference', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.route('**/api/v1/extensions', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          extensions: [
            {
              type: 'mcp',
              server: {
                name: 'Documents',
                enable: true,
                mode: 'http',
                runtime_info: { status: 'connected', tool_count: 2 },
              },
            },
            {
              type: 'skill',
              skill: {
                name: 'notes',
                display_name: 'Meeting notes',
                description: 'Summarize calls',
              },
            },
          ],
        },
      },
    }),
  );
  await page.goto('/home/extensions');
  const search = page.getByRole('textbox', {
    name: 'Search installed extensions',
  });
  const tabs = page.getByRole('tablist', { name: 'Extension format' });
  const cards = page.locator('[data-slot="card"]');
  await expect(cards).toHaveCount(2);
  for (const width of [320, 768, 1220]) {
    await page.setViewportSize({ width, height: 800 });
    await expect(tabs.getByRole('tab')).toHaveCount(4);
    for (const control of [
      search,
      page.getByRole('button', { name: 'Plugin Tasks' }),
      page.getByRole('button', { name: 'Debug Info' }),
      ...(await tabs.getByRole('tab').all()),
    ]) {
      await expect(control).toBeInViewport({ ratio: 1 });
      await control.click({ trial: true });
    }
    const toolbar = await search.boundingBox();
    const debug = await page
      .getByRole('button', { name: 'Debug Info' })
      .boundingBox();
    expect(debug!.y).toBeCloseTo(toolbar!.y, 0);
    expect(await tabs.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(
      true,
    );
  }
  const grouping = page.getByRole('switch', { name: 'Group by format' });
  await grouping.click();
  await expect(page.getByRole('heading', { name: /MCP/ })).toBeVisible();
  await tabs.getByRole('tab', { name: 'Skill' }).click();
  await expect(grouping).toBeDisabled();
  await expect(cards).toHaveCount(1);
  await search.fill('documents');
  await expect(page.getByText('No extensions match "documents"')).toBeVisible();
  await tabs.getByRole('tab', { name: 'All' }).click();
  await expect(grouping).toBeChecked();
  await expect(cards).toHaveCount(1);
  await expect(cards).toContainText('Documents');
  await page.getByRole('button', { name: 'Clear', exact: true }).click();
  await expect(cards).toHaveCount(2);
  await cards.filter({ hasText: 'Meeting notes' }).click();
  await expect(page).toHaveURL(/\/home\/skills\?id=notes/);
});

test('the sidebar and installed cards reuse the same icon across filters and navigation', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const plugin = {
    install_source: 'marketplace',
    install_info: {},
    debug: false,
    manifest: {
      manifest: {
        metadata: {
          author: 'qa',
          name: 'demo',
          label: { en_US: 'Demo' },
          version: '1.0.0',
          description: { en_US: 'Icon test' },
        },
        spec: {},
      },
    },
  };
  await page.route('**/api/v1/plugins', (route) =>
    route.fulfill({ json: { code: 0, data: { plugins: [plugin] } } }),
  );
  await page.route('**/api/v1/extensions', (route) =>
    route.fulfill({
      json: { code: 0, data: { extensions: [{ type: 'plugin', plugin }] } },
    }),
  );
  let requests = 0;
  await page.route('**/api/v1/plugins/qa/demo/authenticated-icon', (route) => {
    requests++;
    return route.fulfill({
      contentType: 'image/svg+xml',
      body: '<svg width="32" height="32" xmlns="http://www.w3.org/2000/svg"><circle cx="16" cy="16" r="16"/></svg>',
    });
  });
  await page.goto('/home/extensions');
  const icon = page.locator('[data-slot="card"] img');
  await expect(icon).toHaveJSProperty('naturalWidth', 32);
  const url = await icon.getAttribute('src');
  for (const name of ['Plugin', 'MCP', 'All']) {
    await page.getByRole('tab', { name }).click();
    if (name === 'MCP') await expect(icon).toHaveCount(0);
    else await expect(icon).toHaveAttribute('src', url!);
  }
  await page.getByRole('switch', { name: 'Group by format' }).click();
  await expect(icon).toHaveAttribute('src', url!);
  await page.getByRole('button', { name: 'Dashboard', exact: true }).click();
  await expect(page).toHaveURL(/\/home\/monitoring/);
  await page.goBack();
  await expect(icon).toHaveAttribute('src', url!);
  expect(requests).toBe(1);
});
