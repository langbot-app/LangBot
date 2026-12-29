import { expect, test, type Page } from './observed';
import type { ApiRespPlugins } from '@/app/infra/entities/api';
import {
  api,
  apiUrl,
  extensionFileChooser,
  openApp,
  restartCore,
  token,
} from './stack';

const id = 'RockChinQ/FAQManager';
const plugin = '/api/v1/plugins/' + id;
const manager = '/home/plugin-pages?id=' + encodeURIComponent(id + '/manager');

async function preview(page: Page) {
  const chooser = await extensionFileChooser(page);
  await chooser.setFiles(process.env.LANGBOT_FAQ_PACKAGE!);
  const dialog = page.getByRole('dialog', {
    name: 'Preview Local Plugin Package',
  });
  await expect(dialog.getByText('FAQ Manager', { exact: true })).toBeVisible();
  await expect(dialog.getByText('RockChinQ', { exact: true })).toBeVisible();
  return dialog;
}

async function faqPage(page: Page) {
  const frame = page.frameLocator('iframe[title^="RockChinQ/FAQManager"]');
  // The form is in the HTML before the Page SDK has completed its first read.
  await expect(frame.locator('#count')).toHaveText(/\d+ \/ \d+ entries/, {
    timeout: 20_000,
  });
  return frame;
}

async function add(
  frame: ReturnType<Page['frameLocator']>,
  question: string,
  answer: string,
) {
  await frame.locator('#questionInput').fill(question);
  await frame.locator('#answerInput').fill(answer);
  await frame.locator('#addBtn').click();
  const row = frame.locator('.entry').filter({ hasText: question });
  await expect(row.locator('.entry-a')).toHaveText(answer);
  return row;
}

// Search in the iframe filters its local list. Read the installed plugin via
// a separate HTTP request to catch stale storage even when the DOM is correct.
async function search(page: Page, query: string) {
  const { results } = await api(page.request, 'POST', plugin + '/page-api', {
    page_id: 'manager',
    method: 'POST',
    endpoint: '/search',
    body: { query },
  });
  return results;
}

test('cancel a local FAQ package preview without installing it', async ({
  page,
}) => {
  const installs: string[] = [];
  page.on('request', (r) => {
    if (new URL(r.url()).pathname === '/api/v1/plugins/install/local')
      installs.push(r.method());
  });
  const dialog = await preview(page);
  await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  const { plugins }: ApiRespPlugins = await api(
    page.request,
    'GET',
    '/api/v1/plugins',
  );
  const names = plugins.map((p) => p.manifest.manifest.metadata.name);
  expect(names).toContain('agent-runner-qa');
  expect(names).not.toContain('FAQManager');
  for (const path of [plugin, plugin + '/config']) {
    const missing = await page.request.get(apiUrl + path, {
      headers: { Authorization: 'Bearer ' + token },
    });
    expect(missing.status()).toBe(404);
  }
  expect(installs).toEqual([]);
});

async function installAndApprove(page: Page) {
  const dialog = await preview(page);
  const submitted = page.waitForResponse(
    (r) => new URL(r.url()).pathname === '/api/v1/plugins/install/local',
  );
  await dialog.getByRole('button', { name: 'Confirm Install' }).click();
  const { code, data } = await (await submitted).json();
  expect(code).toBe(0);
  const task = '/api/v1/system/tasks/' + data.task_id;
  await expect
    .poll(async () => (await api(page.request, 'GET', task)).runtime, {
      timeout: 45_000,
    })
    .toMatchObject({ done: true, exception: null });

  // Fresh installations require an explicit review before the Page can run.
  await page.goto('/home/extensions?id=' + encodeURIComponent(id));
  await expect(
    page.getByRole('button', { name: 'Plugin permissions Needs approval' }),
  ).toBeVisible();
  await page.getByRole('button', { name: 'Grant', exact: true }).click();
  await page
    .getByRole('dialog', { name: 'Grant plugin permissions' })
    .getByRole('button', { name: /^Grant \d+$/ })
    .click();
  // The detail endpoint can return 404 while the worker is starting.
  await expect
    .poll(
      async () => {
        const { plugins }: ApiRespPlugins = await api(
          page.request,
          'GET',
          '/api/v1/plugins',
        );
        return plugins.find((p) => {
          const { author, name } = p.manifest.manifest.metadata;
          return author + '/' + name === id;
        });
      },
      { timeout: 45_000 },
    )
    .toMatchObject({
      status: 'initialized',
      permission_status: { pending_confirmation: false },
    });
  await page.goto(manager);
  return faqPage(page);
}

test('install FAQ Manager from a local package and open its page', async ({
  page,
}) => {
  const frame = await installAndApprove(page);
  await expect(frame.locator('#list')).toContainText('No FAQ entries yet');
});

test('edit a FAQ answer and find the revised entry after Core restart', async ({
  page,
}) => {
  await openApp(page, manager);
  const frame = await faqPage(page);
  const question = 'Where do I return the parcel?';
  const row = await add(frame, question, 'DEPOT421');
  const [original] = await search(page, 'DEPOT421');
  expect(original.id).toBeTruthy();
  await row.getByRole('button', { name: 'Edit' }).click();
  await frame.locator('#editA').fill('DEPOT867');
  await frame.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(row.locator('.entry-a')).toHaveText('DEPOT867');
  await page.goto('about:blank');
  await restartCore();
  await page.goto(manager);
  await expect(row.locator('.entry-a')).toHaveText('DEPOT867', {
    timeout: 20_000,
  });
  expect(await search(page, 'DEPOT867')).toEqual([
    { id: original.id, question, answer: 'DEPOT867' },
  ]);
  expect(await search(page, 'DEPOT421')).toEqual([]);
});

test('delete one FAQ entry without removing the other answer', async ({
  page,
}) => {
  await openApp(page, manager);
  const frame = await faqPage(page);
  const keep = await add(frame, 'Pickup time', 'SLOT146');
  const remove = await add(frame, 'Packing time', 'SLOT583');
  await frame.locator('#searchInput').fill('SLOT583');
  await expect(keep).toHaveCount(0);
  await remove.getByRole('button', { name: 'Delete' }).click();
  await expect(remove).toHaveCount(0);
  await page.reload();
  await expect(keep.locator('.entry-a')).toHaveText('SLOT146');
  await expect(remove).toHaveCount(0);
  expect(await search(page, 'SLOT583')).toEqual([]);
  expect(await search(page, 'SLOT146')).toHaveLength(1);
});

async function removalDialog(page: Page) {
  await openApp(page, '/home/extensions?id=' + encodeURIComponent(id));
  await page.getByRole('button', { name: 'Delete', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Delete Confirmation' });
  await expect(dialog).toContainText(id);
  await expect(dialog.getByRole('checkbox')).not.toBeChecked();
  return dialog;
}

test('cancel plugin removal with data deletion selected and keep the installed page', async ({
  page,
}) => {
  const deletes: string[] = [];
  page.on('request', (r) => {
    if (r.method() === 'DELETE') deletes.push(new URL(r.url()).pathname);
  });
  const dialog = await removalDialog(page);
  await dialog.getByRole('checkbox').check();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toHaveCount(0);
  await page.goto(manager);
  await expect((await faqPage(page)).locator('#count')).toHaveText(/^2 \/ /);
  expect(await search(page, 'DEPOT867')).toHaveLength(1);
  expect(deletes).toEqual([]);
});

test('require fresh approval and isolate retained FAQ entries on reinstall', async ({
  page,
}) => {
  const dialog = await removalDialog(page);
  const installation = async () =>
    (await api(page.request, 'GET', plugin + '/permissions')).installation_uuid;
  const previous = await installation();
  expect(previous).toBeTruthy();
  expect(await search(page, 'SLOT146')).toHaveLength(1);
  const stats = await api(page.request, 'POST', plugin + '/page-api', {
    page_id: 'dashboard',
    endpoint: '/stats',
    method: 'GET',
  });
  expect(stats.total_entries).toBe(2);
  const removed = page.waitForResponse(
    (r) =>
      r.request().method() === 'DELETE' && new URL(r.url()).pathname === plugin,
  );
  await dialog.getByRole('button', { name: 'Confirm Delete' }).click();
  const response = await removed;
  expect(new URL(response.url()).searchParams.get('delete_data')).toBe('false');
  expect((await response.json()).code).toBe(0);
  await expect(page).toHaveURL('/home/extensions', { timeout: 45_000 });
  const { plugins }: ApiRespPlugins = await api(
    page.request,
    'GET',
    '/api/v1/plugins',
  );
  const names = plugins.map((p) => p.manifest.manifest.metadata.name);
  expect(names).toContain('agent-runner-qa');
  expect(names).not.toContain('FAQManager');
  const frame = await installAndApprove(page);
  // FAQManager keys storage by installation, even within the same workspace.
  const current = await installation();
  expect(current).toBeTruthy();
  expect(current).not.toBe(previous);
  await expect(frame.locator('#list')).toContainText('No FAQ entries yet');
  expect(await search(page, 'SLOT146')).toEqual([]);
  expect(await search(page, 'DEPOT867')).toEqual([]);
  await add(frame, 'New pickup time', 'SLOT762');
  await page.reload();
  await expect(frame.locator('#count')).toHaveText(/^1 \/ /);
  expect(await search(page, 'SLOT762')).toHaveLength(1);
});

const desk = '/api/v1/plugins/e2e/DeliveryDesk';
const depot = (page: Page) => page.locator('input[name="depot"]');

async function openDesk(page: Page) {
  await openApp(page, '/home/extensions?id=e2e%2FDeliveryDesk');
  const { installation_uuid } = await api(
    page.request,
    'GET',
    desk + '/permissions',
  );
  expect(installation_uuid).toBeTruthy();
  const path = '/plugins/webhooks/' + installation_uuid + '/parcel';
  const card = page.getByTestId('plugin-webhooks');
  await expect(card.getByText('Parcel intake', { exact: true })).toBeVisible();
  const address = card.locator('input[readonly]').first();
  expect(new URL(await address.inputValue()).pathname).toBe(path);
  // The displayed prefix can point to a deployment. Only use our isolated Core.
  return apiUrl + path;
}

async function submitDesk(page: Page) {
  const [saved] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'PUT' && r.url().endsWith(desk + '/config'),
    ),
    page.getByRole('button', { name: 'Save Config', exact: true }).click(),
  ]);
  expect((await saved.json()).code).toBe(0);
}

async function waitForDesk(page: Page) {
  // A successful save precedes registration. Wait only for calls that need a live worker.
  await expect
    .poll(
      async () => {
        const { plugins }: ApiRespPlugins = await api(
          page.request,
          'GET',
          '/api/v1/plugins',
        );
        return plugins.find(
          (p) => p.manifest.manifest.metadata.name === 'DeliveryDesk',
        )?.status;
      },
      { timeout: 30_000 },
    )
    .toBe('initialized');
}

async function saveDesk(page: Page) {
  await submitDesk(page);
  await waitForDesk(page);
}

test('discard an unsaved plugin configuration and apply a saved label to the next delivery', async ({
  page,
}) => {
  const endpoint = await openDesk(page);
  const field = depot(page);
  await expect(field).toHaveValue('Arrival');
  await field.fill('Unpublished');
  await page.reload();
  await expect(field).toHaveValue('Arrival');
  await field.fill('West depot');
  await saveDesk(page);
  await page.reload();
  await expect(field).toHaveValue('West depot');
  const delivery = await page.request.post(endpoint + '/label', {
    data: { order: 'West-17' },
  });
  expect(delivery.status()).toBe(200);
  expect(await delivery.json()).toMatchObject({ depot: 'West depot' });
});

test('remove a saved plugin attachment without dropping the other settings', async ({
  page,
}) => {
  const endpoint = await openDesk(page);
  await depot(page).fill('Packing desk');
  const files = '/api/v1/plugins/config-files';
  const [upload] = await Promise.all([
    page.waitForResponse(
      (r) => r.request().method() === 'POST' && r.url().endsWith(files),
    ),
    page.locator('#file-input-packing').setInputFiles({
      name: 'bins.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from('A001'),
    }),
  ]);
  const { file_key: key } = (await upload.json()).data;
  expect(key).toBeTruthy();
  const label = page.getByTitle(key, { exact: true });
  await expect(label).toBeVisible();
  await saveDesk(page);
  await page.reload();
  await expect(label).toBeVisible();
  const read = async () =>
    (await api(page.request, 'GET', desk + '/config')).config;
  expect(await read()).toMatchObject({
    depot: 'Packing desk',
    packing: { file_key: key },
  });
  await label
    .locator('..')
    .locator('..')
    .getByTitle('Delete', { exact: true })
    .click();
  await expect(page.locator('#file-input-packing')).toBeAttached();
  const [removed] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'DELETE' &&
        decodeURIComponent(new URL(r.url()).pathname) === files + '/' + key,
    ),
    saveDesk(page),
  ]);
  expect(await removed.json()).toMatchObject({
    code: 0,
    data: { deleted: true },
  });
  await page.reload();
  await expect(depot(page)).toHaveValue('Packing desk');
  await expect(label).toHaveCount(0);
  expect((await read()).packing).toBeFalsy();
  const delivery = await page.request.post(endpoint + '/packing', {
    data: { order: 'PK190' },
  });
  expect(await delivery.json()).toEqual({
    depot: 'Packing desk',
    attached: false,
  });
});

test('match the plugin webhook URL to its installation and open a delivered request', async ({
  page,
}) => {
  const endpoint = await openDesk(page);
  const history = page.getByTestId('plugin-webhook-deliveries');
  const row = history
    .getByTestId('plugin-webhook-delivery')
    .filter({ hasText: '/parcel/received' });
  const refresh = history.getByRole('button', { name: 'Refresh' });
  await expect(refresh).toBeEnabled();
  await expect(row).toHaveCount(0);
  const sent = await page.request.post(endpoint + '/received?zone=Dock49', {
    data: { order: 'BOX781' },
  });
  expect(sent.status()).toBe(200);
  await refresh.click();
  await expect(row).toHaveCount(1);
  await expect(row).toContainText('200');
  await row.click();
  const sheet = page.getByRole('dialog');
  await expect(sheet).toContainText('BOX781');
  await expect(sheet).toContainText('/parcel/received?zone');
  await expect(sheet).not.toContainText('Dock49');
});

test('filter failed webhook deliveries and restore the successful rows', async ({
  page,
}) => {
  const endpoint = await openDesk(page);
  const history = page.getByTestId('plugin-webhook-deliveries');
  const accepted = await page.request.post(endpoint + '/accepted', {
    data: { order: 'PN232' },
  });
  expect(accepted.status()).toBe(200);
  const rejected = await page.request.post(endpoint + '/incomplete', {
    data: {},
  });
  expect(rejected.status()).toBe(422);
  await history.getByRole('button', { name: 'Refresh' }).click();
  const rows = history.getByTestId('plugin-webhook-delivery');
  const bad = rows.filter({ hasText: '/parcel/incomplete' });
  const good = rows.filter({ hasText: '/parcel/accepted' });
  await expect(bad).toContainText('422');
  await expect(good).toContainText('200');
  const filter = history.getByRole('switch', { name: 'Failed only' });
  await filter.click();
  await expect(good).toHaveCount(0);
  await expect(bad).toContainText('422');
  await filter.click();
  await expect(good).toContainText('200');
  await expect(bad).toHaveCount(1);
});

test('recover the saved plugin settings on immediate reload without submitting twice', async ({
  page,
}) => {
  const endpoint = await openDesk(page);
  const field = depot(page);
  const writes: string[] = [];
  const reads: number[] = [];
  page.on('request', (r) => {
    if (r.method() === 'PUT' && r.url().endsWith(desk + '/config'))
      writes.push(r.method());
  });
  page.on('response', (r) => {
    if (
      r.request().method() === 'GET' &&
      [desk, desk + '/config'].includes(new URL(r.url()).pathname)
    )
      reads.push(r.status());
  });
  await field.fill('Reload counter');
  await submitDesk(page);
  const [detail, saved] = await Promise.all([
    api(page.request, 'GET', desk),
    api(page.request, 'GET', desk + '/config'),
    page.reload(),
  ]);
  expect(detail.plugin.enabled).toBe(true);
  expect(saved.config.depot).toBe('Reload counter');
  await expect(field).toHaveValue('Reload counter', { timeout: 25_000 });
  expect(reads.length).toBeGreaterThanOrEqual(2);
  expect(reads.every((status) => status === 200)).toBe(true);
  expect(writes).toEqual(['PUT']);
  await waitForDesk(page);
  const result = await page.request.post(endpoint + '/reload', {
    data: { order: 'RELOAD-24' },
  });
  expect(result.status()).toBe(200);
  expect(await result.json()).toMatchObject({ depot: 'Reload counter' });
});

test('read the newest of two back-to-back saves in both tabs and the live webhook', async ({
  page,
  context,
}) => {
  const endpoint = await openDesk(page);
  const other = await context.newPage();
  expect(await openDesk(other)).toBe(endpoint);
  const id = (await api(page.request, 'GET', desk + '/permissions'))
    .installation_uuid;
  for (const value of ['First desk', 'Last desk 北区']) {
    await api(page.request, 'PUT', desk + '/config', { depot: value });
    const [detail, saved] = await Promise.all([
      api(other.request, 'GET', desk),
      api(page.request, 'GET', desk + '/config'),
    ]);
    expect(detail.plugin.plugin_config.depot).toBe(value);
    expect(saved.config.depot).toBe(value);
  }
  await Promise.all([page.reload(), other.reload()]);
  for (const tab of [page, other]) {
    await expect(depot(tab)).toHaveValue('Last desk 北区', { timeout: 25_000 });
  }
  expect(
    (await api(page.request, 'GET', desk + '/permissions')).installation_uuid,
  ).toBe(id);
  await waitForDesk(page);
  const result = await page.request.post(endpoint + '/latest', {
    data: { order: 'LATEST-1' },
  });
  expect(result.status()).toBe(200);
  expect(await result.json()).toMatchObject({ depot: 'Last desk 北区' });
});

test('a reload during a neighboring save discards only the local draft', async ({
  page,
  context,
}) => {
  await openDesk(page);
  const other = await context.newPage();
  await openDesk(other);
  await depot(other).fill('Unsaved neighbor');
  await depot(page).fill('Published desk');
  await submitDesk(page);
  await expect(depot(other)).toHaveValue('Unsaved neighbor');
  const writes: string[] = [];
  other.on('request', (r) => {
    if (r.method() === 'PUT' && r.url().endsWith(desk + '/config'))
      writes.push(r.method());
  });
  await other.reload();
  await expect(depot(other)).toHaveValue('Published desk', { timeout: 25_000 });
  expect(writes).toEqual([]);
  expect((await api(page.request, 'GET', desk + '/config')).config.depot).toBe(
    'Published desk',
  );
});

test('an offline plugin save preserves the draft and the old worker until explicit retry', async ({
  page,
  request,
  context,
}) => {
  const endpoint = await openDesk(page);
  const read = async () =>
    (await api(request, 'GET', desk + '/config')).config.depot;
  const live = async (order: string) => {
    const result = await request.post(endpoint + '/recovery', {
      data: { order },
    });
    expect(result.status()).toBe(200);
    return (await result.json()).depot;
  };
  const previous = await read();
  const next = 'Recovered depot';
  expect(previous).not.toBe(next);
  await depot(page).fill(next);
  const failed = page.waitForEvent(
    'requestfailed',
    (r) => r.method() === 'PUT' && r.url().endsWith(desk + '/config'),
  );
  await context.setOffline(true);
  try {
    await page
      .getByRole('button', { name: 'Save Config', exact: true })
      .click();
    await failed;
    await expect(page.getByText(/Configuration save failed/)).toBeVisible();
    await expect(depot(page)).toHaveValue(next);
    expect(await read()).toBe(previous);
    expect(await live('OFFLINE-1')).toBe(previous);
  } finally {
    await context.setOffline(false);
  }
  await submitDesk(page);
  await page.reload();
  await expect(depot(page)).toHaveValue(next, { timeout: 25_000 });
  await waitForDesk(page);
  expect(await read()).toBe(next);
  expect(await live('ONLINE-2')).toBe(next);
});
