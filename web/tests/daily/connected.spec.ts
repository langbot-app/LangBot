import { expect, test, type Page } from './observed';
import {
  account,
  consent,
  englishApp,
  signInWithPassword,
} from './space-login';
import { api, restartCore } from './stack';

const owner = 'admin@langbot.test';
const shares = '/api/v1/space-share/';

test.beforeEach(async ({ page }) => englishApp(page));

test('Bind the local owner through consent and keep password access across a Core restart', async ({
  page,
  browser,
  baseURL,
}) => {
  await signInWithPassword(page, owner, 'admin');
  const local = await account(page, owner);
  expect(local).toMatchObject({ account_type: 'local', has_password: true });
  const accountId = local.account_uuid;
  await consent(page, owner, 'bind');
  expect(await account(page, owner)).toMatchObject({
    account_type: 'space',
    has_password: true,
    account_uuid: accountId,
  });
  await page.goto('about:blank');
  await restartCore();
  expect(await account(page, owner)).toMatchObject({
    account_type: 'space',
    has_password: true,
    account_uuid: accountId,
  });
  // Keep the restored session separate from the password sign-in.
  const fresh = await browser.newPage({ baseURL });
  try {
    await englishApp(fresh);
    await signInWithPassword(fresh, owner, 'admin');
    expect(await account(fresh, owner)).toMatchObject({
      account_type: 'space',
      has_password: true,
      account_uuid: accountId,
    });
  } finally {
    await fresh.close();
  }
});

test('Open the same bound account through Space in a fresh browser after restart', async ({
  page,
  request,
}) => {
  const original = await api(request, 'GET', '/api/v1/user/info');
  expect(original.account_uuid).toBeTruthy();
  await consent(page, owner, 'login');
  expect(await account(page, owner)).toMatchObject({
    account_type: 'space',
    has_password: true,
    account_uuid: original.account_uuid,
  });
  await expect(
    page.getByRole('button', { name: 'Change Password', exact: true }),
  ).toBeVisible();
});

async function submitForReview(
  page: Page,
  kind: 'skill' | 'prompt' | 'workflow' | 'mcp',
  endpoint: string,
  open: () => Promise<void>,
) {
  const [items] = await Promise.all([
    page.waitForResponse((r) => {
      const url = new URL(r.url());
      return (
        url.pathname === shares + 'items' &&
        url.searchParams.get('type') === kind
      );
    }),
    open(),
  ]);
  expect(await items.json()).toMatchObject({
    code: 0,
    data: { available: true, items: [] },
  });
  const dialog = page.getByRole('dialog');
  await dialog.getByPlaceholder('my-prompt').fill('depot-' + kind);
  await dialog
    .getByText('Display name', { exact: true })
    .locator('..')
    .locator('input')
    .fill('Parcel desk');
  await dialog
    .getByText('Description', { exact: true })
    .locator('..')
    .locator('textarea')
    .fill('Track arrivals');
  const [sent] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' &&
        new URL(r.url()).pathname === shares + endpoint,
    ),
    dialog.getByRole('button', { name: 'Submit for review' }).click(),
  ]);
  expect(sent.status()).toBe(200);
  const item = 'e2e/depot-' + kind;
  expect(await sent.json()).toMatchObject({
    code: 0,
    data: { submission: { item_id: item, status: 'pending' } },
  });
  await expect(
    dialog.getByText('Submitted for review', { exact: true }),
  ).toBeVisible();
  await expect(dialog).toContainText(item + ' is waiting for a manual review.');
}

test('Submit the prompt draft for review without saving it to the source chat', async ({
  page,
}) => {
  await consent(page, owner, 'login');
  await page.goto('/home/pipelines?id=' + process.env.LANGBOT_PARCEL_PIPELINE!);
  const input = page
    .getByRole('button', { name: 'Prompt library', exact: true })
    .locator('../..')
    .locator('textarea')
    .first();
  await expect(input).toHaveValue('Answer in English.');
  const draft = 'Track {{ parcel }} at the depot.';
  await input.fill(draft);
  await submitForReview(page, 'prompt', 'prompts', () =>
    page.getByRole('button', { name: 'Share', exact: true }).click(),
  );
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(input).toHaveValue(draft);
});

test('Send the published Skill package and keep its original revision', async ({
  page,
  request,
}) => {
  await consent(page, owner, 'login');
  const path = '/api/v1/skills/depot-skill';
  const skill = async () => (await api(request, 'GET', path)).skill;
  const before = await skill();
  expect(before.revision).toBeTruthy();
  await page.goto('/home/skills?id=depot-skill');
  await expect(page.locator('#instructions')).toHaveValue('Confirm depot 731.');
  await submitForReview(page, 'skill', 'skills/depot-skill', () =>
    page.getByRole('button', { name: 'Share to Space', exact: true }).click(),
  );
  expect((await skill()).revision).toBe(before.revision);
});

test('Submit a workflow without its local model binding and retain the saved graph', async ({
  page,
  request,
}) => {
  await consent(page, owner, 'login');
  const graph = {
    nodes: [
      {
        id: 'start',
        type: 'start',
        name: 'Start',
        config: { type: 'message' },
      },
      {
        id: 'lookup',
        type: 'llm',
        name: 'Lookup',
        config: {
          model_uuid: process.env.LANGBOT_PARCEL_MODEL!,
          prompt: 'Check {{ trigger.text }}',
        },
      },
      {
        id: 'answer',
        type: 'reply',
        name: 'Answer',
        config: { text: '{{ lookup.text }}' },
      },
    ],
    edges: [
      { from: 'start', to: 'lookup' },
      { from: 'lookup', to: 'answer' },
    ],
  };
  const { workflow } = await api(request, 'POST', '/api/v1/workflows', {
    name: 'Parcel tracking',
    graph,
  });
  await page.goto('/home/workflows?id=' + workflow.uuid);
  await expect(page.getByTestId('step-lookup')).toBeVisible();
  await page
    .locator('header')
    .first()
    .getByRole('button', { name: 'More', exact: true })
    .click();
  await submitForReview(page, 'workflow', 'workflows/' + workflow.uuid, () =>
    page.getByTestId('workflow-share-space').click(),
  );
  const { workflow: saved } = await api(
    request,
    'GET',
    '/api/v1/workflows/' + workflow.uuid,
  );
  expect(saved.graph).toMatchObject(graph);
});

test('Share the tool discovered through the synthetic MCP protocol without invoking it', async ({
  page,
  request,
}) => {
  await consent(page, owner, 'login');
  const name = 'parcel-desk';
  const url = 'https://parcel.example.test/mcp';
  await page.goto('/home/mcp?id=new');
  await page.locator('input[name="name"]').fill(name);
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await page.locator('input[name="url"]').fill(url);
  await page.getByRole('button', { name: 'Submit', exact: true }).click();
  await expect(page).toHaveURL('/home/mcp?id=' + name);
  const server = async () =>
    (await api(request, 'GET', '/api/v1/mcp/servers/' + name)).server;
  const tool = {
    name: 'parcel_window',
    description: 'Find the delivery window',
  };
  await expect.poll(server, { timeout: 15_000 }).toMatchObject({
    enable: true,
    extra_args: { url },
    runtime_info: { status: 'connected', tools: [tool] },
  });
  await page.reload();
  await expect(page.getByText(/parcel_window/).first()).toBeVisible();
  const endpoint = 'mcp/' + name;
  await submitForReview(page, 'mcp', endpoint, async () => {
    const [preview] = await Promise.all([
      page.waitForResponse((r) =>
        r.url().endsWith(shares + endpoint + '/preview'),
      ),
      page.getByRole('button', { name: 'Share to Space', exact: true }).click(),
    ]);
    expect(await preview.json()).toMatchObject({
      code: 0,
      data: { payload: { mode: 'remote', url, tools: [tool] } },
    });
  });
  expect((await server()).runtime_info.status).toBe('connected');
});

test('Send the installed plugin package and release notes to the local review inbox', async ({
  page,
}) => {
  await consent(page, owner, 'login');
  await page.goto(
    '/home/extensions?id=' + encodeURIComponent('e2e/DeliveryDesk'),
  );
  const path = '/api/v1/plugins/e2e/DeliveryDesk/space-upload';
  const [config] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(path + '/config')),
    page
      .getByRole('button', { name: 'Upload to Extension Market', exact: true })
      .click(),
  ]);
  expect(await config.json()).toMatchObject({
    code: 0,
    data: {
      source: 'local',
      debug: false,
      space_connected: true,
      author_matches: true,
    },
  });
  const dialog = page.getByRole('dialog', {
    name: 'Upload plugin to Extension Market',
  });
  await dialog.locator('#space-upload-changelog').fill('Add parcel receipts');
  await dialog.getByRole('button', { name: 'Next: Confirm & Upload' }).click();
  const [upload] = await Promise.all([
    page.waitForResponse(
      (r) => r.request().method() === 'POST' && r.url().endsWith(path),
    ),
    dialog.getByRole('button', { name: 'Start Upload' }).click(),
  ]);
  expect(upload.request().postDataJSON()).toMatchObject({
    sync_github: false,
    changelog: 'Add parcel receipts',
  });
  expect(await upload.json()).toMatchObject({
    code: 0,
    data: { git: null, submission: { status: 'pending' } },
  });
  await expect(
    dialog.getByText('Plugin Uploaded Successfully!', { exact: true }),
  ).toBeVisible();
});
