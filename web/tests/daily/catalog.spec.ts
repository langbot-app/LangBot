import { expect, test, type Page } from './observed';
import { api, apiUrl, openApp, restartCore } from './stack';
import type { ApiRespPlugins, ApiRespSkills } from '@/app/infra/entities/api';

const repo = 'https://github.com/fixture-desk/orders';
const skillLink = repo + '/blob/main/docs/parcel-guide/SKILL.md';
const pluginRoot = '/api/v1/plugins';
const skills = '/api/v1/skills';
const desk = pluginRoot + '/e2e/DeliveryDesk';
const market =
  '/home/add-extension?install=1&extension_type=plugin&author=e2e&name=DeliveryDesk&version=0.1.0';
const detail = '/home/extensions?id=e2e%2FDeliveryDesk';
const button = (page: Page, name: string) =>
  page.getByRole('button', { name, exact: true });
const response = (page: Page, path: string) =>
  page.waitForResponse(
    (r) =>
      r.request().method() === 'POST' && new URL(r.url()).pathname === path,
  );

async function info(page: Page, name: string) {
  const result: ApiRespPlugins = await api(page.request, 'GET', pluginRoot);
  return result.plugins.find(
    (p) =>
      p.manifest.manifest.metadata.name === name &&
      p.manifest.manifest.metadata.author === 'e2e',
  );
}

async function installed(
  page: Page,
  name: string,
  version: string,
  source: string,
) {
  await expect
    .poll(() => info(page, name), { timeout: 45000 })
    .toMatchObject({
      status: 'initialized',
      install_source: source,
      permission_status: { pending_confirmation: false },
      manifest: { manifest: { metadata: { version } } },
    });
}

async function approve(page: Page, name: string) {
  const id = 'e2e/' + name;
  const path = pluginRoot + '/' + id + '/permissions';
  const before = await api(page.request, 'GET', path);
  expect(before.pending_confirmation).toBe(true);
  // A release's repository and manifest can have different identifiers.
  // Review that package on its own detail page, using the installed identity.
  if (name === 'ReleaseDesk') {
    await page.goto('/home/extensions?id=' + encodeURIComponent(id));
    await expect(
      button(page, 'Plugin permissions Needs approval'),
    ).toBeVisible();
    await button(page, 'Grant').click();
  } else {
    await page
      .getByTestId('install-permission-review')
      .getByRole('button', { name: 'Grant', exact: true })
      .click();
  }
  const confirm = page.getByRole('dialog', {
    name: 'Grant plugin permissions',
  });
  const [saved] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'PUT' && new URL(r.url()).pathname === path,
      { timeout: 60_000 },
    ),
    confirm.getByRole('button', { name: /^Grant \d+$/ }).click(),
  ]);
  expect(saved.request().postDataJSON().confirm).toBe(true);
  expect((await saved.json()).code).toBe(0);
  await expect(confirm).toHaveCount(0);
  expect(await api(page.request, 'GET', path)).toMatchObject({
    installation_uuid: before.installation_uuid,
    pending_confirmation: false,
    enabled: true,
  });
}

async function completed(
  page: Page,
  result: { code: number; data: { task_id: number } },
) {
  expect(result.code).toBe(0);
  expect(result.data.task_id).toBeDefined();
  await expect
    .poll(
      async () =>
        (
          await api(
            page.request,
            'GET',
            '/api/v1/system/tasks/' + result.data.task_id,
          )
        ).runtime,
      { timeout: 45000 },
    )
    .toMatchObject({ done: true, exception: null });
}

async function github(page: Page, url: string) {
  await openApp(page, '/home/add-extension');
  await button(page, 'Manual Add').click();
  await page.getByRole('button', { name: /^Install from GitHub/ }).click();
  await page
    .getByPlaceholder('GitHub repository, Release, or SKILL.md link')
    .fill(url);
}

async function preview(page: Page) {
  await github(page, skillLink);
  const [ready] = await Promise.all([
    response(page, skills + '/install/github/preview'),
    button(page, 'Confirm').click(),
  ]);
  expect(await ready.json()).toMatchObject({
    code: 0,
    data: { skills: [{ name: 'parcel-guide', description: 'Shipping guide' }] },
  });
  await expect(page.getByText('Shipping guide', { exact: true })).toBeVisible();
}

async function skillNames(page: Page) {
  const result: ApiRespSkills = await api(page.request, 'GET', skills);
  return result.skills.map((item) => item.name).sort();
}

test('closing a repository skill preview leaves both directories uninstalled', async ({
  page,
}) => {
  const before = await skillNames(page);
  await preview(page);
  await page.keyboard.press('Escape');
  await expect(page.getByText('Shipping guide', { exact: true })).toHaveCount(
    0,
  );
  expect(await skillNames(page)).toEqual(before);
});

test('import only the directory named by the skill link and read its instructions', async ({
  page,
}) => {
  const before = await skillNames(page);
  await preview(page);
  const [saved] = await Promise.all([
    response(page, skills + '/install/github'),
    button(page, 'Confirm').click(),
  ]);
  expect(saved.request().postDataJSON()).toMatchObject({
    asset_url: skillLink,
    owner: 'fixture-desk',
    repo: 'orders',
    release_tag: 'main',
  });
  expect(await saved.json()).toMatchObject({
    code: 0,
    data: { skills: [{ name: 'parcel-guide' }] },
  });
  expect(await skillNames(page)).toEqual([...before, 'parcel-guide'].sort());
  await page.goto('/home/skills?id=parcel-guide');
  await expect(page.locator('#instructions')).toHaveValue(
    'Use the north depot.',
  );
});

test('resolve release metadata alongside branch refs and install the selected package', async ({
  page,
}) => {
  await github(page, repo);
  const [refs, releases] = await Promise.all([
    response(page, pluginRoot + '/github/refs'),
    response(page, pluginRoot + '/github/releases'),
    button(page, 'Confirm').click(),
  ]);
  expect(await refs.json()).toMatchObject({
    code: 0,
    data: {
      default_branch: 'main',
      branches: [{ name: 'main', commit_sha: 'a'.repeat(40) }],
    },
  });
  expect(await releases.json()).toMatchObject({
    code: 0,
    data: { releases: [{ id: 47, tag_name: 'v0.1.0' }] },
  });
  const [assets] = await Promise.all([
    response(page, pluginRoot + '/github/release-assets'),
    page.getByText('Parcel release', { exact: true }).click(),
  ]);
  expect(await assets.json()).toMatchObject({
    code: 0,
    data: { assets: [{ id: 93, name: 'orders.lbpkg' }] },
  });
  await page.getByText('orders.lbpkg', { exact: true }).click();
  expect(await info(page, 'ReleaseDesk')).toBeUndefined();
  const [submitted] = await Promise.all([
    response(page, pluginRoot + '/install/github'),
    button(page, 'Confirm').click(),
  ]);
  expect(submitted.request().postDataJSON()).toEqual({
    owner: 'fixture-desk',
    repo: 'orders',
    asset_id: 93,
    release_id: 47,
    release_tag: 'v0.1.0',
  });
  await completed(page, await submitted.json());
  await approve(page, 'ReleaseDesk');
  await installed(page, 'ReleaseDesk', '0.1.0', 'github');
  await page.goto('/home/extensions?id=e2e%2FReleaseDesk');
  await expect(page.locator('input[name="depot"]')).toHaveValue('Arrival');
});

test('cancel a linked marketplace version without installing a second plugin', async ({
  page,
}) => {
  await openApp(page, market);
  const dialog = page.getByRole('dialog');
  await expect(
    dialog.getByRole('button', { name: 'Confirm', exact: true }),
  ).toBeEnabled();
  await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(await info(page, 'DeliveryDesk')).toBeUndefined();
  await installed(page, 'ReleaseDesk', '0.1.0', 'github');
});

test('install the requested compatible marketplace version and save a local setting', async ({
  page,
}) => {
  await openApp(page, market);
  const [submitted] = await Promise.all([
    response(page, pluginRoot + '/install/marketplace'),
    page
      .getByRole('dialog')
      .getByRole('button', { name: 'Confirm', exact: true })
      .click(),
  ]);
  expect(submitted.request().postDataJSON()).toMatchObject({
    plugin_author: 'e2e',
    plugin_name: 'DeliveryDesk',
    plugin_version: '0.1.0',
  });
  await completed(page, await submitted.json());
  await approve(page, 'DeliveryDesk');
  await installed(page, 'DeliveryDesk', '0.1.0', 'marketplace');
  await page.goto(detail);
  await page.locator('input[name="depot"]').fill('Harbor 71');
  const [save] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.url().endsWith(desk + '/config') && r.request().method() === 'PUT',
    ),
    button(page, 'Save Config').click(),
  ]);
  expect((await save.json()).code).toBe(0);
  await installed(page, 'DeliveryDesk', '0.1.0', 'marketplace');
  expect((await api(page.request, 'GET', desk + '/config')).config.depot).toBe(
    'Harbor 71',
  );
});

test('cancel then confirm an update and verify the new worker with the original settings after restart', async ({
  page,
  request,
}) => {
  const installation = async () =>
    (await api(request, 'GET', desk + '/permissions')).installation_uuid;
  const id = await installation();
  expect(id).toBeTruthy();
  await openApp(page, detail);
  const update = button(page, 'Update to v0.2.0');
  await update.click();
  const dialog = page.getByRole('dialog', { name: 'Update Confirmation' });
  await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
  await installed(page, 'DeliveryDesk', '0.1.0', 'marketplace');
  await update.click();
  const [upgraded] = await Promise.all([
    response(page, desk + '/upgrade'),
    button(page, 'Confirm Update').click(),
  ]);
  await completed(page, await upgraded.json());
  await installed(page, 'DeliveryDesk', '0.2.0', 'marketplace');
  await page.goto('about:blank');
  await restartCore();
  await installed(page, 'ReleaseDesk', '0.1.0', 'github');
  await installed(page, 'DeliveryDesk', '0.2.0', 'marketplace');
  expect(await installation()).toBe(id);
  await page.goto(detail);
  await expect(page.locator('input[name="depot"]')).toHaveValue('Harbor 71');
  const delivery = await request.post(
    apiUrl + '/plugins/webhooks/' + id + '/parcel/catalog',
    { data: { order: 'A-71' } },
  );
  expect(delivery.status()).toBe(200);
  expect(await delivery.json()).toEqual({
    depot: 'Harbor 71',
    revision: 2,
    attached: false,
  });
  await page.goto('/home/skills?id=parcel-guide');
  await expect(page.locator('#instructions')).toHaveValue(
    'Use the north depot.',
  );
});
