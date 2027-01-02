import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

const unlimited = {
  max_bots: -1,
  max_pipelines: -1,
  max_knowledge_bases: -1,
  max_extensions: -1,
};
const resourceLimits = { bots: 2, pipelines: 3, knowledge: 4, extensions: 6 };
const fields = {
  bots: 'max_bots',
  pipelines: 'max_pipelines',
  knowledge: 'max_knowledge_bases',
  extensions: 'max_extensions',
} as const;
const labels = {
  bots: 'Create Bots',
  pipelines: 'Create Processors',
  knowledge: 'Create Knowledge',
} as const;
const types = ['plugin', 'mcp', 'skill'] as const;
const marketplaceEntry = (label: string, type: (typeof types)[number]) => ({
  id: 1,
  author: 'quota-qa',
  name: label.toLowerCase().replaceAll(' ', '-'),
  label: { en_US: label },
  description: { en_US: `${label} description` },
  type,
  latest_version: '1.0.0',
  install_count: 0,
  like_count: 0,
  components: {},
  tags: [],
  repository: 'https://example.invalid/extension',
  icon: '',
  created_at: '',
  updated_at: '',
});

async function installQuotaFixtures(
  page: Page,
  source: 'local' | 'cloud_projection',
  limits: typeof unlimited,
) {
  const workspace = {
    ...makeWorkspaceEntry('workspace-playwright', 'Quota workspace', source),
    limitation:
      source === 'cloud_projection'
        ? limits
        : {
            max_bots: 0,
            max_pipelines: 0,
            max_knowledge_bases: 0,
            max_extensions: 0,
          },
  };
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [workspace],
  });
  const installationPosts: string[] = [];
  page.on('request', (request) => {
    if (
      request.method() === 'POST' &&
      /\/(plugins|skills|mcp)\//.test(request.url())
    )
      installationPosts.push(request.url());
  });
  const fulfill = (
    route: Parameters<Parameters<Page['route']>[1]>[0],
    data: unknown,
  ) => route.fulfill({ json: { code: 0, data } });
  await page.route('**/api/v1/system/info', (route) =>
    fulfill(route, {
      debug: false,
      version: 'quota-contract',
      edition: 'community',
      cloud_service_url: 'https://space.langbot.app',
      enable_marketplace: true,
      allow_modify_login_info: true,
      disable_models_service: false,
      limitation: source === 'local' ? limits : unlimited,
      outbound_ips: [],
      wizard_status: 'completed',
      wizard_progress: null,
    }),
  );
  await page.route('**/api/v1/platform/bots', (route) =>
    fulfill(route, {
      bots: Array.from({ length: 2 }, (_, i) => ({
        uuid: `quota-bot-${i}`,
        name: `Quota Bot ${i}`,
        description: '',
        adapter: 'aiocqhttp',
        enable: true,
        updated_at: '2026-03-08T10:00:00Z',
      })),
    }),
  );
  await page.route('**/api/v1/agents', (route) =>
    fulfill(route, {
      agents: Array.from({ length: 3 }, (_, i) => ({
        uuid: `quota-pipeline-${i}`,
        name: `Quota Pipeline ${i}`,
        description: '',
        kind: 'pipeline',
        updated_at: '2026-03-08T10:00:00Z',
      })),
    }),
  );
  await page.route('**/api/v1/knowledge/bases', (route) =>
    fulfill(route, {
      bases: Array.from({ length: 4 }, (_, i) => ({
        uuid: `quota-kb-${i}`,
        name: `Quota Knowledge ${i}`,
        description: '',
        updated_at: '2026-03-08T10:00:00Z',
      })),
    }),
  );
  await page.route('**/api/v1/plugins', (route) =>
    fulfill(route, {
      plugins: [
        {
          plugin_id: 'quota-qa/installed-plugin',
          install_source: 'marketplace',
          debug: false,
          manifest: {
            manifest: {
              metadata: {
                author: 'quota-qa',
                name: 'installed-plugin',
                label: { en_US: 'Installed plugin' },
                version: '1.0.0',
              },
              spec: {},
            },
          },
        },
      ],
    }),
  );
  await page.route('**/api/v1/mcp/servers', (route) =>
    fulfill(route, {
      servers: Array.from({ length: 2 }, (_, i) => ({
        name: `installed-mcp-${i}`,
        enable: true,
        runtime_info: { status: 'connected' },
      })),
    }),
  );
  await page.route('**/api/v1/skills', (route) =>
    fulfill(route, {
      skills: Array.from({ length: 3 }, (_, i) => ({
        name: `installed-skill-${i}`,
        display_name: `Installed skill ${i}`,
        description: '',
        updated_at: '2026-03-08T10:00:00Z',
      })),
    }),
  );
  const grid = types.map((type) => marketplaceEntry(`Grid ${type}`, type));
  const recommended = types.map((type) =>
    marketplaceEntry(`Recommended ${type}`, type),
  );
  await page.route('**/api/v1/marketplace/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/recommendation-lists'))
      return fulfill(route, {
        lists: recommended.map((plugin, i) => ({
          uuid: `recommendation-${i}`,
          label: { en_US: `${plugin.type} picks` },
          sort_order: i,
          plugins: [plugin],
        })),
      });
    if (path.endsWith('/extensions/search'))
      return fulfill(route, { extensions: grid, total: grid.length });
    if (path.endsWith('/search') || path.endsWith('/plugins'))
      return fulfill(route, { plugins: grid, total: grid.length });
    const plugin = [...grid, ...recommended].find((entry) =>
      decodeURIComponent(path).endsWith(`/quota-qa/${entry.name}`),
    );
    if (plugin) return fulfill(route, { plugin });
    return route.fallback();
  });
  return {
    installationPosts,
    cards: [...grid, ...recommended].map((entry) => entry.label.en_US),
  };
}

async function openDailyQuota(
  page: Page,
  source: 'local' | 'cloud_projection',
  used: number,
  time = '2026-03-08T12:00:00Z',
) {
  await page.clock.install({ time: new Date(time) });
  await installQuotaFixtures(page, source, unlimited);
  const quota = {
    used,
    limit: 100,
    enforced: true,
    period: 'day',
    timezone: 'UTC',
    period_start: '2026-03-08T00:00:00Z',
    resets_at: '2026-03-09T00:00:00Z',
  };
  let requests = 0;
  await page.route('**/api/v1/workspaces/current/message-quota', (route) => {
    requests++;
    const request = route.request();
    expect(request.method()).toBe('GET');
    expect(request.headers()['x-workspace-id']).toBe('workspace-playwright');
    return route.fulfill({
      json: {
        code: 0,
        data: { ...quota, remaining: quota.limit - quota.used },
      },
    });
  });
  await page.goto('/home/bots');
  await expect(
    page.getByRole('button', { name: 'Models', exact: true }),
  ).toBeVisible();
  return {
    quota,
    meter: page.locator('[data-daily-message-quota]'),
    requestCount: () => requests,
  };
}

test('cloud_projection: daily message quota warns at 80% and shows a pause notice at the limit', async ({
  page,
}) => {
  const { meter, quota } = await openDailyQuota(page, 'cloud_projection', 79);
  const bar = meter.getByRole('progressbar');
  const upgrade = meter.getByRole('button', { name: 'Upgrade plan' });
  await expect(meter.getByText("Today's messages")).toBeVisible();
  await expect(meter.getByText('79 / 100')).toBeVisible();
  await expect(meter.getByText('21 left')).toBeVisible();
  await expect(bar).toHaveAttribute('aria-valuenow', '79');

  quota.used = 80;
  await page.clock.fastForward(60_000);
  await expect(meter.getByText('Almost used up')).toBeVisible();
  await expect(bar).toHaveAttribute('aria-valuenow', '80');
  await expect(upgrade).toHaveCount(0);

  quota.used = 100;
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(meter.getByText('100 / 100')).toBeVisible();
  await expect(bar).toHaveAttribute('aria-valuenow', '100');
  await expect(meter.getByText(/New messages are paused until/)).toBeVisible();
  await expect(upgrade).toBeEnabled();
});

test('cloud_projection: daily message quota clears exhaustion after midnight UTC without a reload', async ({
  page,
}) => {
  const { meter, quota } = await openDailyQuota(
    page,
    'cloud_projection',
    100,
    '2026-03-08T23:59:30Z',
  );
  await expect(meter.getByText(/New messages are paused until/)).toBeVisible();
  quota.period_start = quota.resets_at;
  quota.resets_at = '2026-03-10T00:00:00Z';
  quota.used = 0;
  // Cross the reset boundary before the first 60-second polling interval.
  await page.clock.fastForward(33_000);
  await expect(meter.getByText('100 left')).toBeVisible();
  await expect(meter.getByRole('progressbar')).toHaveAttribute(
    'aria-valuenow',
    '0',
  );
  await expect(meter.getByText(/New messages are paused until/)).toHaveCount(0);
  await expect(meter.getByRole('button', { name: 'Upgrade plan' })).toHaveCount(
    0,
  );
});

test('local: daily message quota is never requested on mount, refresh or polling', async ({
  page,
}) => {
  const { meter, requestCount } = await openDailyQuota(page, 'local', 100);
  await page.evaluate(() => {
    window.dispatchEvent(new Event('focus'));
    window.dispatchEvent(new Event('langbot:message-quota-refresh'));
  });
  await page.clock.fastForward(61_000);
  await page
    .getByRole('button', { name: 'Add Extension', exact: true })
    .click();
  await expect(
    page.getByRole('button', { name: 'Manual Add', exact: true }),
  ).toBeVisible();
  await expect(meter).toHaveCount(0);
  expect(requestCount()).toBe(0);
});

for (const source of ['local', 'cloud_projection'] as const) {
  for (const resource of Object.keys(
    resourceLimits,
  ) as (keyof typeof resourceLimits)[]) {
    test(`${source}: only the ${resource} resource is blocked at its own quota`, async ({
      page,
    }) => {
      const limits = {
        ...unlimited,
        [fields[resource]]: resourceLimits[resource],
      };
      await installQuotaFixtures(page, source, limits);
      await page.goto('/home/bots');
      for (const [key, label] of Object.entries(labels)) {
        const button = page.getByRole('button', { name: label, exact: true });
        if (key !== resource) await expect(button).toBeEnabled();
      }
      if (resource !== 'extensions') {
        await expect(
          page.getByRole('button', {
            name: labels[resource as keyof typeof labels],
            exact: true,
          }),
        ).toBeDisabled();
      }
      await page
        .getByRole('button', { name: 'Add Extension', exact: true })
        .click();
      const manual = page.getByRole('button', {
        name: 'Manual Add',
        exact: true,
      });
      if (resource === 'extensions') {
        await expect(manual).toBeDisabled();
        await manual.locator('..').focus();
        await expect(
          page.getByText(
            'The Extensions limit (6) for this workspace has been reached. Delete one existing item before creating another.',
            { exact: true },
          ),
        ).toBeVisible();
      } else await expect(manual).toBeEnabled();
      if (resource !== 'extensions') {
        const button = page.getByRole('button', {
          name: labels[resource as keyof typeof labels],
          exact: true,
        });
        await button.locator('..').focus();
        await expect(
          page.getByText(
            `The ${labels[resource as keyof typeof labels].slice(7)} limit (${resourceLimits[resource]}) for this workspace has been reached. Delete one existing item before creating another.`,
            { exact: true },
          ),
        ).toBeVisible();
      }
    });
  }

  test(`${source}: every grid, recommended and manual install entry respects the mixed extension quota`, async ({
    page,
  }) => {
    const limits = { ...unlimited, max_extensions: 6 };
    const { cards, installationPosts } = await installQuotaFixtures(
      page,
      source,
      limits,
    );
    await page.goto('/home/add-extension');
    await expect(
      page.getByRole('button', { name: 'Manual Add', exact: true }),
    ).toBeDisabled();
    for (const name of cards) {
      const card = page.getByRole('button', {
        name: `View Details: ${name}`,
        exact: true,
      });
      if (name.startsWith('Grid ')) await card.click();
      else await card.press('Enter');
      const preview = page.getByRole('dialog', { name, exact: true });
      await expect(preview).toContainText(`${name} description`);
      await expect(preview).toContainText('limit (6) for this workspace');
      await expect(
        preview.getByRole('button', { name: 'Install', exact: true }),
      ).toBeDisabled();
      await expect(page.getByRole('dialog', { name: /^Install / })).toHaveCount(
        0,
      );
      await expect(preview.locator(':focus')).toHaveCount(1);
      await page.keyboard.press('Escape');
      await expect(card).toBeFocused();
    }
    expect(installationPosts).toEqual([]);

    // One free slot enables every entry again, including each recommended type.
    limits.max_extensions = 7;
    await page.reload();
    await expect(
      page.getByRole('button', { name: 'Manual Add', exact: true }),
    ).toBeEnabled();
    for (const name of cards) {
      const card = page.getByRole('button', {
        name: `View Details: ${name}`,
        exact: true,
      });
      await expect(card).toBeEnabled();
      await card.click();
      const preview = page.getByRole('dialog', { name, exact: true });
      await expect(preview).toContainText(`${name} description`);
      await preview
        .getByRole('button', { name: 'Install', exact: true })
        .click();
      const confirmation = page.getByRole('dialog', { name: /^Install / });
      await confirmation.getByRole('button', { name: 'Cancel' }).click();
      await expect(page.getByRole('dialog')).toHaveCount(0);
    }
    expect(installationPosts).toEqual([]);
  });
}

test('marketplace skill requires explicit confirmation after preview', async ({
  page,
}) => {
  const { installationPosts } = await installQuotaFixtures(
    page,
    'local',
    unlimited,
  );
  const installs: unknown[] = [];
  await page.route('**/api/v1/plugins/install/marketplace', (route) => {
    installs.push(route.request().postDataJSON());
    return route.fulfill({ json: { code: 0, data: { task_id: 42 } } });
  });
  await page.goto('/home/add-extension');
  await page.getByText('Grid skill', { exact: true }).click();
  const preview = page.getByRole('dialog', { name: 'Grid skill', exact: true });
  await expect(preview).toContainText('quota-qa/grid-skill');
  await expect(preview).toContainText('1.0.0');
  const source = preview.getByRole('link', { name: 'LangBot Space' });
  const url = new URL(
    await source.evaluate((link: HTMLAnchorElement) => link.href),
  );
  expect(url.origin + url.pathname).toBe(
    'https://space.langbot.app/market/quota-qa/grid-skill',
  );
  expect(url.searchParams.get('utm_content')).toBe('plugin_card');
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog')).toHaveCount(0);
  const card = page.getByRole('button', { name: 'View Details: Grid skill' });
  await expect(card).toBeFocused();
  await page.keyboard.press('Space');
  await preview.getByRole('button', { name: 'Install', exact: true }).click();
  const confirm = page.getByRole('button', { name: 'Confirm', exact: true });
  await expect(confirm).toBeVisible();
  expect(installationPosts).toEqual([]);
  await confirm.click();
  await expect
    .poll(() => installs)
    .toEqual([
      {
        plugin_author: 'quota-qa',
        plugin_name: 'grid-skill',
        plugin_version: '1.0.0',
      },
    ]);
});

test('a recommendation keeps keyboard focus across a full preview cycle', async ({
  page,
}) => {
  await page.setViewportSize({ width: 900, height: 700 });
  await page.clock.install();
  await installQuotaFixtures(page, 'local', unlimited);
  await page.route('**/api/v1/marketplace/recommendation-lists**', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          lists: [
            {
              uuid: 'rotating',
              label: { en_US: 'Picks' },
              plugins: ['First', 'Second'].map((name) =>
                marketplaceEntry(name, 'skill'),
              ),
            },
          ],
        },
      },
    }),
  );
  await page.goto('/home/add-extension');
  const card = page.getByRole('button', { name: 'View Details: First' });
  await expect(page.getByText('1 / 2', { exact: true })).toBeVisible();
  await card.press('Enter');
  await expect(page.getByRole('dialog', { name: 'First' })).toBeVisible();
  await page.clock.fastForward(11000);
  await page.keyboard.press('Escape');
  await expect(card).toBeFocused();
  await page.clock.fastForward(11000);
  await expect(
    page.getByRole('button', { name: 'View Details: Second' }),
  ).toBeVisible();
});
