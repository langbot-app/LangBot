import { expect, test } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

test('the default knowledge engine is valid without clicking its card', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.goto('/home/knowledge?id=new');
  const engine = page.locator('[data-guide="knowledge-engine"]');
  const selected = engine.getByRole('radio', {
    name: /Minimal Knowledge Engine/,
  });
  await page.locator('input[name="name"]').fill('Handbook');
  await page.locator('input[name="description"]').focus();
  const next = page.locator('#kb-form').getByRole('button', { name: 'Next' });
  await next.click();
  await expect(selected).toBeChecked();
  await expect(engine.getByText('Knowledge engine is required')).toHaveCount(0);
  await expect(engine.locator('[data-slot="form-message"]')).toHaveCount(0);
  const creation = page.waitForRequest(
    (req) => req.method() === 'POST' && req.url().endsWith('/knowledge/bases'),
  );
  await next.click();
  await page.getByRole('button', { name: 'Create draft', exact: true }).click();
  expect((await creation).postDataJSON().knowledge_engine_plugin_id).toBe(
    'builtin/minimal-knowledge',
  );
});

for (const reload of [false, true]) {
  test(`knowledge engine installation keeps fields and requires explicit selection${reload ? ' after reload' : ''}`, async ({
    page,
  }) => {
    await installLangBotApiMocks(page, { authenticated: true });
    let finished = false,
      installs = 0;
    const searches: Record<string, unknown>[] = [];
    const engine = {
      plugin_id: 'qa/engine',
      name: { en_US: 'Installed QA Engine' },
      description: { en_US: 'Registered knowledge engine description' },
      creation_schema: [],
      retrieval_schema: [],
      capabilities: [],
    };
    await page.route('**/api/v1/knowledge/engines', (route) =>
      route.fulfill({
        json: { code: 0, data: { engines: finished ? [engine] : [] } },
      }),
    );
    await page.route('**/api/v1/marketplace/**/search', async (route) => {
      searches.push(route.request().postDataJSON());
      const plugin = (name: string, label: string) => ({
        author: 'qa',
        name,
        label: { en_US: label },
        description: { en_US: `${label} description` },
        latest_version: '2.0.0',
        type: 'plugin',
        components: { KnowledgeEngine: 1 },
        install_count: 10,
      });
      await route.fulfill({
        json: {
          code: 0,
          data: {
            total: 2,
            extensions: [
              plugin('engine', 'QA Engine'),
              plugin('long-engine', 'A much longer engine display label'),
            ],
          },
        },
      });
    });
    await page.route('**/api/v1/plugins/install/marketplace', async (route) => {
      installs++;
      expect(route.request().postDataJSON()).toEqual({
        plugin_author: 'qa',
        plugin_name: 'engine',
        plugin_version: '2.0.0',
        auto_confirm_permissions: true,
      });
      await route.fulfill({ json: { code: 0, data: { task_id: 42 } } });
    });
    await page.route('**/api/v1/system/tasks/42', (route) =>
      route.fulfill({
        json: {
          code: 0,
          data: {
            id: 42,
            name: 'plugin-install-marketplace',
            runtime: { done: finished, exception: null },
            task_context: {
              current_action: 'Downloading',
              metadata: { progress_percent: 20 },
            },
          },
        },
      }),
    );
    await page.goto('/home/knowledge?id=new');
    await page.locator('input[name="name"]').fill('Engine choice test');
    await expect(page.locator('input[name="description"]')).toBeVisible();
    const next = page.locator('#kb-form').getByRole('button', { name: 'Next' });
    await next.click();
    const gallery = page.getByRole('radiogroup', {
      name: 'Knowledge Engine',
      exact: true,
    });
    const checked = gallery.locator('[role="radio"][aria-checked="true"]');
    await expect(next).toBeDisabled();
    const first = page.getByRole('button', {
      name: 'Install QA Engine',
      exact: true,
    });
    const second = page.getByRole('button', {
      name: 'Install A much longer engine display label',
      exact: true,
    });
    await expect(first).toBeVisible();
    await expect(second).toBeVisible();
    // The install can only resume after a reload once its task exists.
    const taskPolled =
      reload && page.waitForRequest('**/api/v1/system/tasks/42');
    await first.click();
    await expect(first).toContainText('%');
    await expect(second).toBeDisabled();
    if (reload) {
      await expect.poll(() => installs).toBe(1);
      await taskPolled;
      await page.reload();
      await expect(page.locator('input[name="name"]')).toBeVisible();
      await page.locator('input[name="name"]').fill('Recovered engine choice');
      await next.click();
      await expect(checked).toHaveCount(0);
    }
    finished = true;
    await expect(
      page
        .getByRole('status')
        .filter({ hasText: 'QA Engine is installed and ready to select' }),
    ).toBeVisible({ timeout: 15000 });
    await expect(checked).toHaveCount(0);
    await expect(next).toBeDisabled();
    const option = gallery.getByRole('radio', { name: /Installed QA Engine/ });
    await expect(
      option.getByText('Registered knowledge engine description'),
    ).toBeVisible();
    await option.click();
    await expect(
      page.getByText('QA Engine is installed and ready to select'),
    ).toHaveCount(0);
    await expect(next).toBeEnabled();
    await expect(option).toHaveAttribute('aria-checked', 'true');
    await expect(checked).toHaveCount(1);
    await expect(
      page.getByText('Knowledge engine is required', { exact: true }),
    ).toHaveCount(0);
    expect(installs).toBe(1);
    expect(searches.length).toBeGreaterThan(0);
    for (const request of searches)
      expect(request).toMatchObject({
        component_filter: 'KnowledgeEngine',
        type_filter: 'plugin',
      });
  });
}

test('an installed engine that is unavailable links to its plugin and can be refreshed in place', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  let ready = false;
  const metadata = {
    author: 'qa',
    name: 'library',
    label: { en_US: 'QA Library' },
    version: '1.0.0',
  };
  await page.route('**/api/v1/plugins', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          plugins: [
            { manifest: { manifest: { metadata, spec: {} } }, enabled: false },
          ],
        },
      },
    }),
  );
  await page.route('**/api/v1/marketplace/**/search', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          total: 1,
          extensions: [
            {
              ...metadata,
              type: 'plugin',
              components: { KnowledgeEngine: 1 },
              latest_version: '1.0.0',
              install_count: 10,
            },
          ],
        },
      },
    }),
  );
  await page.route('**/api/v1/knowledge/engines', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          engines: ready
            ? [
                {
                  plugin_id: 'qa/library',
                  name: metadata.label,
                  creation_schema: [],
                  capabilities: [],
                },
              ]
            : [],
        },
      },
    }),
  );
  await page.goto('/home/knowledge?id=new');
  await page.locator('input[name="name"]').fill('Sales handbook');
  await page.locator('#kb-form').getByRole('button', { name: 'Next' }).click();
  const installed = page.locator('[data-engine-group="installed"]');
  await expect(installed.getByRole('link')).toHaveAttribute(
    'href',
    '/home/extensions?id=qa%2Flibrary',
  );
  await expect(installed.getByRole('radio')).toHaveCount(0);
  ready = true;
  await installed.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(
    installed.getByRole('radio', { name: /QA Library/ }),
  ).toBeChecked();
  await page.locator('#kb-form').getByRole('button', { name: 'Back' }).click();
  await expect(page.locator('input[name="name"]')).toHaveValue(
    'Sales handbook',
  );
});
