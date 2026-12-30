import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

// The config read API masks sensitive keys (including nested file_key) as ***.
const REDACTED_CONFIG = {
  name: 'demo',
  private_key: { file_key: '***', mimetype: '***' },
  logo: { file_key: 'old_logo.png', mimetype: 'image/png' },
};

async function mockPluginConfig(
  page: Page,
  options: {
    failSave?: boolean;
    startingReads?: number;
    conflict?: boolean;
  } = {},
) {
  await installLangBotApiMocks(page, { authenticated: true });
  const plugin = {
    enabled: true,
    permission_status: {
      compatibility_mode: false,
      pending_confirmation: false,
    },
    install_source: 'marketplace',
    install_info: {},
    debug: false,
    components: [],
    manifest: {
      manifest: {
        metadata: {
          author: 'qa',
          name: 'files',
          version: '1.0.0',
          label: { en_US: 'File config fixture' },
          description: { en_US: 'File config fixture' },
        },
        spec: {
          config: [
            {
              name: 'name',
              type: 'string',
              label: { en_US: 'Name' },
              required: false,
              default: '',
            },
            {
              name: 'private_key',
              type: 'file',
              label: { en_US: 'Private key' },
              required: false,
              default: null,
            },
            {
              name: 'logo',
              type: 'file',
              label: { en_US: 'Logo' },
              required: false,
              default: null,
            },
          ],
        },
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
  let detailReads = 0;
  await page.route('**/api/v1/plugins/qa/files', (route) => {
    const status =
      ++detailReads <= (options.startingReads ?? 0)
        ? 'unmounted'
        : 'initialized';
    return route.fulfill({
      json: { code: 0, data: { plugin: { ...plugin, status } } },
    });
  });
  const saves: Record<string, unknown>[] = [];
  const revisions: (string | undefined)[] = [];
  await page.route('**/api/v1/plugins/qa/files/config', async (route) => {
    if (route.request().method() === 'PUT') {
      saves.push(route.request().postDataJSON());
      revisions.push(route.request().headers()['x-langbot-config-revision']);
      if (options.conflict && saves.length === 1)
        return route.fulfill({
          status: 409,
          json: { code: 'plugin_config_conflict', msg: 'changed' },
        });
      if (options.failSave)
        return route.fulfill({ status: 500, json: { code: -1, msg: 'boom' } });
      return route.fulfill({
        json: { code: 0, data: options.conflict ? { revision: 'desk:3' } : {} },
      });
    }
    const config = structuredClone(REDACTED_CONFIG);
    if (options.conflict && saves.length) config.name = 'Saved by teammate';
    return route.fulfill({
      json: {
        code: 0,
        data: {
          config,
          revision: options.conflict
            ? saves.length
              ? 'desk:2'
              : 'desk:1'
            : undefined,
        },
      },
    });
  });
  let uploads = 0;
  await page.route('**/api/v1/plugins/config-files', (route) => {
    uploads += 1;
    return route.fulfill({
      json: { code: 0, data: { file_key: `plugin_config_new_${uploads}.bin` } },
    });
  });
  const deletes: string[] = [];
  await page.route('**/api/v1/plugins/config-files/*', (route) => {
    deletes.push(decodeURIComponent(route.request().url().split('/').pop()!));
    return route.fulfill({ json: { code: 0, data: { deleted: true } } });
  });
  await page.goto('/home/extensions?id=qa%2Ffiles');
  await expect(
    page.getByRole('tab', { name: 'Documentation' }),
  ).toHaveAttribute('aria-selected', 'true');
  await expect(page.locator('input[name="name"]')).toHaveCount(0);
  await page.getByRole('tab', { name: 'Configuration' }).click();
  await expect(page.getByText('old_logo.png')).toBeVisible();
  return { saves, deletes, detailReads, revisions };
}

test('a restarting plugin opens the requested configuration after loading without a write', async ({
  page,
}) => {
  const { saves, deletes, detailReads } = await mockPluginConfig(page, {
    startingReads: 2,
  });
  expect(detailReads).toBeGreaterThanOrEqual(3);
  await expect(page.locator('input[name="name"]')).toHaveValue('demo');
  expect(saves).toEqual([]);
  expect(deletes).toEqual([]);
});

test('checking documentation preserves the plugin draft without writing it', async ({
  page,
}) => {
  const { saves } = await mockPluginConfig(page);
  const name = page.locator('input[name="name"]');
  await name.fill('Draft name');
  await page.getByRole('tab', { name: 'Documentation' }).click();
  await expect(name).toBeHidden();
  await page.getByRole('tab', { name: 'Configuration' }).click();
  await expect(name).toHaveValue('Draft name');
  expect(saves).toEqual([]);
});

async function upload(page: Page, field: string, name: string) {
  await page.locator(`#file-input-${field}`).setInputFiles({
    name,
    mimeType: 'application/octet-stream',
    buffer: Buffer.from(name),
  });
}

function fileCard(page: Page, fileKey: string) {
  return page.locator(`div[title="${fileKey}"]`);
}

async function removeFile(page: Page, fileKey: string) {
  await page
    .locator('div.flex.items-center', { has: fileCard(page, fileKey) })
    .getByRole('button', { name: 'Delete' })
    .click();
  await expect(fileCard(page, fileKey)).toHaveCount(0);
}

async function save(page: Page) {
  await page.getByRole('button', { name: 'Save Config', exact: true }).click();
}

test('conflicts keep draft files and use the latest version only after explicit reload', async ({
  page,
}) => {
  const { revisions, deletes, saves } = await mockPluginConfig(page, {
    conflict: true,
  });
  const name = page.locator('input[name="name"]');
  await name.fill('My draft');
  await removeFile(page, 'old_logo.png');
  await upload(page, 'logo', 'draft.png');
  const file = fileCard(page, 'plugin_config_new_1.bin');
  await expect(file).toBeVisible();
  await save(page);
  await expect(
    page.getByRole('alert').filter({ hasText: 'Settings changed' }),
  ).toBeVisible();
  await expect(name).toHaveValue('My draft');
  await expect(file).toBeVisible();
  expect(deletes).toEqual([]);
  expect(revisions).toEqual(['desk:1']);
  expect(saves[0]).not.toHaveProperty('revision');
  await page.getByRole('button', { name: 'Discard draft and reload' }).click();
  await expect(name).toHaveValue('Saved by teammate');
  await expect(fileCard(page, 'old_logo.png')).toBeVisible();
  await expect(file).toHaveCount(0);
  for (const value of ['Reviewed', 'Final']) {
    await name.fill(value);
    await save(page);
    await expect.poll(() => saves.at(-1)?.name).toBe(value);
    await expect(
      page.getByRole('button', { name: 'Save Config', exact: true }),
    ).toBeEnabled();
  }
  expect(revisions).toEqual(['desk:1', 'desk:2', 'desk:3']);
  expect(deletes).not.toContain('old_logo.png');
});

test('new file in a sensitive field survives save and the mask is never deleted', async ({
  page,
}) => {
  const { saves, deletes } = await mockPluginConfig(page);
  await removeFile(page, '***');
  await upload(page, 'private_key', 'key.pem');
  await expect(fileCard(page, 'plugin_config_new_1.bin')).toBeVisible();
  await save(page);
  await expect.poll(() => saves.length).toBe(1);
  expect(saves[0].private_key).toMatchObject({
    file_key: 'plugin_config_new_1.bin',
  });
  expect(saves[0].logo).toMatchObject({ file_key: 'old_logo.png' });
  await page.waitForTimeout(500);
  expect(deletes).toEqual([]);
});

test('replacing a file deletes the old one and unused uploads only', async ({
  page,
}) => {
  const { saves, deletes } = await mockPluginConfig(page);
  await removeFile(page, 'old_logo.png');
  await upload(page, 'logo', 'a.png');
  await removeFile(page, 'plugin_config_new_1.bin');
  await upload(page, 'logo', 'b.png');
  await expect(fileCard(page, 'plugin_config_new_2.bin')).toBeVisible();
  await save(page);
  await expect.poll(() => saves.length).toBe(1);
  expect(saves[0].logo).toMatchObject({ file_key: 'plugin_config_new_2.bin' });
  // Unmodified sensitive field is sent back masked; server restores it.
  expect(saves[0].private_key).toMatchObject({ file_key: '***' });
  await expect
    .poll(() => deletes.slice().sort())
    .toEqual(['old_logo.png', 'plugin_config_new_1.bin']);
});

test('saving without file changes deletes nothing', async ({ page }) => {
  const { saves, deletes } = await mockPluginConfig(page);
  await save(page);
  await expect.poll(() => saves.length).toBe(1);
  expect(saves[0]).toMatchObject(REDACTED_CONFIG);
  await page.waitForTimeout(500);
  expect(deletes).toEqual([]);
});

test('a failed save deletes nothing', async ({ page }) => {
  const { saves, deletes } = await mockPluginConfig(page, { failSave: true });
  await removeFile(page, 'old_logo.png');
  await upload(page, 'logo', 'a.png');
  await expect(fileCard(page, 'plugin_config_new_1.bin')).toBeVisible();
  await save(page);
  await expect.poll(() => saves.length).toBe(1);
  await page.waitForTimeout(500);
  expect(deletes).toEqual([]);
});
