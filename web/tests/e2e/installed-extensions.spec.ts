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
  const notes = cards.filter({ hasText: 'Meeting notes' });
  const actions = notes.getByRole('button', { name: 'Actions' });
  await actions.click();
  await page.getByRole('menuitem', { name: /Delete/ }).click();
  await expect(page.getByRole('dialog')).toContainText('Meeting notes');
  await page.keyboard.press('Escape');
  await expect(actions).toBeFocused();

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

test('a failed request for installed extensions can be retried without showing an empty library', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  let offline = true;
  await page.route('**/api/v1/extensions', (route) =>
    offline
      ? route.fulfill({
          status: 503,
          json: { code: -1, msg: 'Temporary failure' },
        })
      : route.fulfill({ json: { code: 0, data: { extensions: [] } } }),
  );
  await page.goto('/home/extensions');
  const empty = page.getByText('No extensions installed');
  const retry = page.getByRole('button', { name: 'Retry', exact: true });
  await expect(retry).toBeVisible();
  await expect(empty).toBeHidden();
  offline = false;
  await retry.click();
  await expect(empty).toBeVisible();
  await expect(retry).toBeHidden();
});

test('a matching installed MCP card in the market opens tools instead of installing again', async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await installLangBotApiMocks(page, {
    authenticated: true,
    mcpServers: [{ name: 'qa__docs' }],
  });
  await page.route('**/api/v1/marketplace/extensions/search', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          total: 1,
          extensions: [
            {
              author: 'qa',
              name: 'docs',
              type: 'mcp',
              label: { en_US: 'QA Documents' },
              description: { en_US: 'Document tools' },
              tags: [],
              status: 'live',
              install_count: 7,
              like_count: 0,
            },
          ],
        },
      },
    }),
  );
  await page.goto('/home/add-extension');
  const filter = page.getByRole('button', { name: 'MCP', exact: true });
  await filter.click();
  await expect(filter).toHaveAttribute('aria-pressed', 'true');
  await page.getByRole('button', { name: 'Installed QA Documents' }).click();
  await expect(page).toHaveURL(/\/home\/mcp\?id=qa__docs$/);
  await expect(page.getByRole('tab', { name: /^Tools/ })).toHaveAttribute(
    'aria-selected',
    'true',
  );
  await expect(page.getByRole('dialog')).toHaveCount(0);
});

test('an empty market keeps requests available and clears all filters in one click', async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await installLangBotApiMocks(page, { authenticated: true });
  await page.goto('/home/add-extension?type=mcp');
  const search = page.getByRole('textbox', { name: /Search extensions/ });
  await search.fill('not-in-catalog');
  await search.press('Enter');
  await expect(page.getByText('No matching extensions')).toBeVisible();
  await page
    .getByRole('button', { name: 'All extensions', exact: true })
    .last()
    .click();
  await expect(page).toHaveURL(/\/home\/add-extension$/);
  await expect(search).toHaveValue('');
  await expect(search).toBeFocused();
  await expect(page.getByText('No extensions available')).toBeVisible();
  await expect(
    page.getByRole('link', { name: 'Request Plugin' }),
  ).toHaveAttribute('href', /plugin-request\.yml/);
});

test('manual GitHub installation preserves the address and branch when going back', async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await installLangBotApiMocks(page, { authenticated: true });
  await page.route('**/api/v1/plugins/github/releases', (route) =>
    route.fulfill({
      json: { code: 0, data: { owner: 'qa', repo: 'docs', releases: [] } },
    }),
  );
  await page.route('**/api/v1/plugins/github/refs', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          owner: 'qa',
          repo: 'docs',
          default_branch: 'main',
          source: { kind: 'direct', host: 'github.com', latency_ms: 12 },
          branches: [
            { name: 'main', commit_sha: '1234567' },
            { name: 'preview', commit_sha: 'abcdef0' },
          ],
          tags: [],
        },
      },
    }),
  );
  await page.goto('/home/add-extension');
  const manual = page.getByRole('button', { name: 'Manual Add' });
  await manual.click();
  const popover = page.locator('[data-slot="popover-content"]');
  const github = popover.getByRole('button', { name: /Install from GitHub/ });
  await github.press('Enter');
  const url = 'https://github.com/qa/docs';
  const input = popover.getByRole('textbox', { name: 'Paste a GitHub URL' });
  await expect(input).toBeFocused();
  await input.fill(url);
  await input.press('Enter');
  const branch = popover.getByRole('button', { name: /preview/ });
  await branch.click();
  await popover.getByRole('button', { name: 'Next' }).click();
  await expect(popover.getByRole('button', { name: /Back/ })).toHaveCount(1);
  await popover.getByRole('button', { name: 'Back to branches' }).click();
  await expect(branch).toHaveAttribute('aria-pressed', 'true');
  await popover.getByRole('button', { name: 'Back to repository URL' }).click();
  await expect(input).toHaveValue(url);
  await expect(input).toBeFocused();
  await popover.getByRole('button', { name: 'Back' }).click();
  await expect(github).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(manual).toBeFocused();
});

test('a disabled MCP server stays inactive across edits and does not expose a stale connection', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const server = {
    name: 'catalog',
    enable: false,
    mode: 'remote',
    extra_args: { url: 'https://example.test/mcp' },
    runtime_info: { status: 'connecting', tools: [] },
  };
  const writes: unknown[] = [];
  await page.route('**/api/v1/mcp/servers/catalog', async (route) => {
    if (route.request().method() === 'PUT')
      writes.push(route.request().postDataJSON());
    await route.fulfill({ json: { code: 0, data: { server } } });
  });
  await page.goto('/home/mcp?id=catalog');
  const hint = page.getByText(
    'Enable the server to see available tools and resources.',
  );
  await expect(hint).toBeVisible();
  await page.getByRole('tab', { name: 'Resources' }).click();
  await expect(hint).toBeVisible();
  await page
    .getByRole('button', { name: 'Configuration', exact: true })
    .click();
  await page.locator('input[name=url]').fill('https://example.test/draft');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect
    .poll(() => writes)
    .toEqual([
      expect.objectContaining({
        enable: false,
        extra_args: expect.objectContaining({
          url: 'https://example.test/draft',
        }),
      }),
    ]);
  await page.getByRole('tab', { name: 'Tools' }).click();
  await expect(hint).toBeVisible();
});

test('MCP logs offer a retry after a failure and retain the previous snapshot', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    mcpServers: [{ name: 'docs' }],
  });
  let failed = true;
  await page.route('**/api/v1/mcp/servers/docs/logs?**', (route) =>
    failed
      ? route.fulfill({ status: 503, json: { code: -1, msg: 'Offline' } })
      : route.fulfill({
          json: {
            code: 0,
            data: {
              logs: [{ ts: 1700000000, level: 'INFO', text: 'Local test log' }],
            },
          },
        }),
  );
  await page.goto('/home/mcp?id=docs');
  await page.getByRole('tab', { name: 'Logs' }).click();
  const retry = page.getByRole('button', { name: 'Retry', exact: true });
  await expect(retry).toBeVisible();
  await expect(page.getByText(/No logs yet/)).toHaveCount(0);
  failed = false;
  await retry.click();
  await expect(page.getByText('Local test log')).toBeVisible();
  failed = true;
  await page
    .getByRole('tabpanel')
    .getByRole('button', { name: /refresh/i })
    .click();
  await expect(retry).toBeVisible();
  await expect(page.getByText('Local test log')).toBeVisible();
});

test('MCP connection polling updates the status without replacing an unsaved URL', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  let connected = false;
  await page.route('**/api/v1/mcp/servers/catalog', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          server: {
            name: 'catalog',
            enable: true,
            mode: 'remote',
            extra_args: { url: 'https://example.test/original' },
            runtime_info: {
              status: connected ? 'connected' : 'connecting',
              tools: [],
            },
          },
        },
      },
    }),
  );
  await page.goto('/home/mcp?id=catalog&tab=config');
  const input = page.locator('input[name=url]');
  await expect(input).toHaveValue('https://example.test/original');
  await input.fill('https://example.test/edited');
  connected = true;
  await expect(page.getByRole('tab', { name: 'Tools 0' })).toBeVisible({
    timeout: 10000,
  });
  await expect(input).toHaveValue('https://example.test/edited');
  await expect(
    page.getByRole('button', { name: 'Save', exact: true }),
  ).toBeEnabled();
});
