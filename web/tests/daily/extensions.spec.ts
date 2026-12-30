import path from 'node:path';
import type { ApiRespSkills } from '@/app/infra/entities/api';
import { expect, test, type APIRequestContext, type Page } from './observed';
import { api, extensionFileChooser, openApp, restartCore } from './stack';

const runner = 'plugin:e2e/agent-runner-qa/default';

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() =>
    localStorage.setItem('langbot_runner_setup_guide_v1', 'completed'),
  );
});

async function agent(request: APIRequestContext, name: string) {
  const data = await api(request, 'POST', '/api/v1/agents', {
    name,
    kind: 'agent',
    supported_event_patterns: ['message.*'],
    config: {
      runner: { id: runner },
      runner_config: { [runner]: { prefix: name } },
    },
  });
  return data.uuid as string;
}

test('correct malformed event data and run an installed agent exactly once', async ({
  request,
  page,
}) => {
  const id = await agent(request, 'Returns');
  await openApp(page, `/home/agents?id=${id}`);
  const panel = page.getByRole('region', { name: 'Event Debug' });
  const run = panel.getByRole('button', { name: 'Run test' });
  await panel.getByRole('button', { name: 'Full JSON' }).click();
  const json = panel.getByRole('textbox', { name: 'Full JSON' });
  await json.fill('{');
  await expect(run).toBeDisabled();
  await expect(panel.getByRole('alert').last()).toContainText('valid JSON');
  const list = async () =>
    (await api(request, 'GET', `/api/v1/agents/${id}/runs`)).items;
  expect(await list()).toHaveLength(0);
  await json.fill(
    JSON.stringify({ text: 'Return the parcel', user_name: 'Clara' }),
  );
  await panel.getByRole('button', { name: 'Common fields' }).click();
  await expect(
    panel.getByRole('textbox', { name: 'Message content', exact: true }),
  ).toHaveValue('Return the parcel');
  await run.click();
  await expect(
    panel.getByText('Returns: Return the parcel', { exact: true }).first(),
  ).toBeVisible({ timeout: 15000 });
  await expect
    .poll(async () => (await list()).map((r: { status: string }) => r.status))
    .toEqual(['completed']);
});

test('disable reminders for one agent without changing a neighboring agent', async ({
  page,
  request,
}) => {
  const id = await agent(request, 'Morning');
  const other = await agent(request, 'Evening');
  await openApp(page, `/home/agents?id=${id}`);
  const control = page.getByRole('switch', {
    name: 'Can set reminders',
    exact: true,
  });
  await expect(control).toBeChecked();
  await control.click();
  const saved = page.waitForResponse(
    (r) =>
      r.request().method() === 'PUT' &&
      r.url().endsWith(`/api/v1/agents/${id}`),
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  expect((await (await saved).json()).code).toBe(0);
  await page.reload();
  await expect(control).not.toBeChecked();
  const read = async (uuid: string) =>
    (await api(request, 'GET', `/api/v1/agents/${uuid}`)).agent.config;
  expect((await read(id)).allow_reminders).toBe(false);
  expect((await read(other)).allow_reminders).not.toBe(false);
  expect((await read(id)).runner_config[runner].prefix).toBe('Morning');
});

async function writeSkill(
  page: Page,
  name: string,
  display: string,
  body: string,
) {
  await openApp(page, '/home/skills?action=create');
  await page.locator('#display_name').fill(display);
  await page.locator('#name').fill(name);
  await page.locator('#description').fill('Customer policy');
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await page.locator('#instructions').fill(body);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/home/skills\\?id=${name}$`));
}

test('edit a skill and verify the published instructions after restart', async ({
  page,
  request,
}) => {
  const name = 'delivery_notes';
  const path = '/api/v1/skills/' + name;
  await writeSkill(page, name, 'Delivery notes', 'Track parcel A');
  await expect(page.locator('#instructions')).toHaveValue('Track parcel A');
  await expect(page.locator('#instructions')).not.toBeEditable();
  await page.locator('#description').fill('Revised policy');
  const saved = page.waitForResponse(
    (r) => r.request().method() === 'PUT' && r.url().endsWith(path),
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  expect((await (await saved).json()).code).toBe(0);
  await restartCore();
  await page.reload();
  await expect(page.locator('#instructions')).toHaveValue('Track parcel A');
  await expect(page.locator('#description')).toHaveValue('Revised policy');
  expect((await api(request, 'GET', path)).skill).toMatchObject({
    instructions: 'Track parcel A',
    description: 'Revised policy',
  });
});

test('deleting a skill preserves a separately created neighbor', async ({
  page,
  request,
}) => {
  await writeSkill(page, 'returns_guide', 'Returns guide', 'Keep returns');
  await writeSkill(
    page,
    'discard_guide',
    'Expired guide',
    'Drop expired instructions',
  );
  await page.getByRole('button', { name: /^Delete$/ }).click();
  const removed = page.waitForResponse(
    (r) =>
      r.request().method() === 'DELETE' &&
      r.url().endsWith('/skills/discard_guide'),
  );
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /^Confirm Delete$/ })
    .click();
  expect((await (await removed).json()).code).toBe(0);
  await page.goto('/home/skills?id=returns_guide');
  await expect(page.locator('#instructions')).toHaveValue('Keep returns');
  await expect(page.getByText('Expired guide', { exact: true })).toHaveCount(0);
  const names = (await api(request, 'GET', '/api/v1/skills')).skills.map(
    (s: { name: string }) => s.name,
  );
  expect(names).toContain('returns_guide');
  expect(names).not.toContain('discard_guide');
});

const skills = '/api/v1/skills';
const upload = skills + '/install/upload';

async function skillNames(page: Page) {
  const result: ApiRespSkills = await api(page.request, 'GET', skills);
  return result.skills.map((skill) => skill.name).sort();
}

async function previewBundle(page: Page, name: string) {
  const chooser = await extensionFileChooser(page);
  const ready = page.waitForResponse(
    (r) =>
      r.request().method() === 'POST' && r.url().endsWith(upload + '/preview'),
  );
  await chooser.setFiles(
    path.join(process.env.LANGBOT_SKILL_ARCHIVES!, name + '.zip'),
  );
  const result = await (await ready).json();
  expect(result.code).toBe(0);
  expect(result.data.skills).toMatchObject([
    { name, source_path: name },
    { name: 'spare-' + name, source_path: 'spare-' + name },
  ]);
  const dialog = page.getByRole('dialog', { name: 'Upload ZIP Package' });
  await expect(dialog.getByText('Follow ' + name + '.')).toBeVisible();
  return dialog;
}

async function importOne(page: Page, name: string) {
  const before = await skillNames(page);
  const dialog = await previewBundle(page, name);
  const spare = dialog.getByRole('button', { name: /spare-/ });
  await spare.getByRole('checkbox').uncheck();
  const saved = page.waitForResponse(
    (r) => r.request().method() === 'POST' && r.url().endsWith(upload),
  );
  await dialog.getByRole('button', { name: 'Confirm Install' }).click();
  const result = await (await saved).json();
  expect(result.code).toBe(0);
  expect(result.data.skills).toMatchObject([{ name }]);
  await expect(page).toHaveURL('/home/skills?id=' + name);
  expect(await skillNames(page)).toEqual([...before, name].sort());
  await expect(page.locator('#instructions')).toHaveValue(
    'Follow ' + name + '.',
  );
  return result.data.skills[0].revision as string;
}

test('cancel a local skill ZIP preview without publishing either skill', async ({
  page,
}) => {
  const before = await skillNames(page);
  const posts: string[] = [];
  page.on('request', (r) => {
    if (new URL(r.url()).pathname === upload) posts.push(r.method());
  });
  const dialog = await previewBundle(page, 'hold-guide');
  await dialog.getByRole('button', { name: /spare-hold-guide/ }).click();
  await expect(dialog.getByText('Follow spare-hold-guide.')).toBeVisible();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toHaveCount(0);
  expect(await skillNames(page)).toEqual(before);
  expect(posts).toEqual([]);
});

test('install only the selected skill and open its bundled reference after reload', async ({
  page,
}) => {
  const name = 'parcel-guide';
  const revision = await importOne(page, name);
  await page.reload();
  await page.getByText('references', { exact: true }).click();
  await page.getByText('zones.txt', { exact: true }).click();
  const editor = page.locator('#instructions');
  await expect(editor).toHaveValue('Zone 17 for parcel-guide.');
  await expect(editor).not.toBeEditable();
  const { skill } = await api(page.request, 'GET', skills + '/' + name);
  expect(skill).toMatchObject({
    name,
    revision,
    instructions: 'Follow parcel-guide.',
  });
});

test('edit imported skill metadata without replacing its instructions or reference file', async ({
  page,
}) => {
  const name = 'returns-guide';
  const endpoint = skills + '/' + name;
  const original = await importOne(page, name);
  expect(original).toBeTruthy();
  const description = 'Updated return policy';
  await page.locator('#description').fill(description);
  const saved = page.waitForResponse(
    (r) => r.request().method() === 'PUT' && r.url().endsWith(endpoint),
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  const response = await saved;
  expect(response.request().postDataJSON().base_revision).toBe(original);
  expect((await response.json()).code).toBe(0);
  await page.reload();
  await expect(page.locator('#description')).toHaveValue(description);
  await expect(page.locator('#instructions')).toHaveValue(
    'Follow returns-guide.',
  );
  const { skill } = await api(page.request, 'GET', endpoint);
  expect(skill.description).toBe(description);
  expect(skill.revision).not.toBe(original);
  const file = await api(
    page.request,
    'GET',
    endpoint + '/files/references/zones.txt',
  );
  expect(file.content).toBe('Zone 17 for returns-guide.');
});

test('connect a loopback MCP server and rediscover its advertised tool after reload', async ({
  page,
  request,
}) => {
  await openApp(page, '/home/mcp?id=new');
  const name = 'daily-shipping';
  await page.locator('input[name="name"]').fill(name);
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await page.locator('input[name="url"]').fill(process.env.LANGBOT_MCP_PEER!);
  await page.getByRole('button', { name: 'Submit', exact: true }).click();
  await expect(page).toHaveURL(/\/home\/mcp\?id=daily-shipping$/);
  await page.reload();
  await expect(page.locator('input[name="url"]')).toHaveValue(
    process.env.LANGBOT_MCP_PEER!,
  );
  await expect(page.getByText(/daily_shipping_status/).first()).toBeVisible({
    timeout: 15000,
  });
  const { server } = await api(request, 'GET', '/api/v1/mcp/servers/' + name);
  expect(server.extra_args.url).toBe(process.env.LANGBOT_MCP_PEER);
  expect(server.enable).toBe(true);
});

const servers = '/api/v1/mcp/servers';

async function waitForTool(page: Page, name: string) {
  await expect
    .poll(
      async () =>
        (await api(page.request, 'GET', servers + '/' + name)).server
          .runtime_info,
      { timeout: 15_000 },
    )
    .toMatchObject({
      status: 'connected',
      tools: expect.arrayContaining([
        expect.objectContaining({ name: 'daily_shipping_status' }),
      ]),
    });
}

async function addPeer(page: Page, name: string) {
  const { uuid } = await api(page.request, 'POST', servers, {
    name,
    mode: 'remote',
    enable: true,
    extra_args: { url: process.env.LANGBOT_MCP_PEER },
  });
  // Creation returns before discovery completes. Start each test with a
  // separate connection so neither the resource cache nor the tools leak.
  await waitForTool(page, name);
  return uuid as string;
}

async function resources(page: Page, name: string) {
  await addPeer(page, name);
  await openApp(page, '/home/mcp?id=' + name);
  await page.getByRole('tab', { name: /^Resources\b/ }).click();
}

async function preview(page: Page, name: string, resource: string) {
  const uri = 'daily://shipping/' + resource;
  const response = page.waitForResponse(
    (r) =>
      r.request().method() === 'POST' &&
      new URL(r.url()).pathname === servers + '/' + name + '/resources/read',
  );
  await page.getByText(uri, { exact: true }).click();
  const result = await response;
  expect(result.request().postDataJSON()).toEqual({ uri, max_bytes: 65536 });
  const body = await result.json();
  expect(body).toMatchObject({
    code: 0,
    data: { server_name: name, uri, source: 'ui_preview' },
  });
  return body.data;
}

test('read an advertised MCP resource and reopen its cached preview', async ({
  page,
}) => {
  const name = 'parcel-tracking';
  await resources(page, name);
  const listed = await api(
    page.request,
    'GET',
    servers + '/' + name + '/resources',
  );
  expect(listed.resources).toContainEqual(
    expect.objectContaining({
      uri: 'daily://shipping/status',
      mime_type: 'text/plain',
    }),
  );
  const text = 'Parcel CX401 arrived at locker 27.';
  const first = await preview(page, name, 'status');
  expect(first).toMatchObject({
    cache_hit: false,
    contents: [{ type: 'text', text, truncated: false }],
  });
  const content = page.getByText(text, { exact: true });
  await expect(content).toBeVisible();
  await page.getByText('daily://shipping/status', { exact: true }).click();
  await expect(content).toHaveCount(0);
  const reopened = await preview(page, name, 'status');
  expect(reopened.cache_hit).toBe(true);
  expect(reopened.contents).toEqual(first.contents);
  await expect(content).toBeVisible();
});

test('truncate a long MCP preview at a complete UTF-8 character', async ({
  page,
}) => {
  const name = 'parcel-manifest';
  await resources(page, name);
  const result = await preview(page, name, 'manifest');
  expect(result.contents).toMatchObject([
    { type: 'text', bytes: 65_541, truncated: true },
  ]);
  // 65,536 bytes fit 21,845 complete characters and one trailing byte.
  const prefix = '箱'.repeat(21_845);
  expect(result.contents[0].text).toBe(prefix);
  await expect(
    page.getByText('Content truncated by byte or token limits', {
      exact: true,
    }),
  ).toBeVisible();
  expect(await page.getByRole('tabpanel').locator('pre').textContent()).toBe(
    prefix,
  );
});

test('omit binary MCP resource bytes from the preview and its response', async ({
  page,
}) => {
  const name = 'parcel-image';
  await resources(page, name);
  const result = await preview(page, name, 'scan');
  expect(result.contents).toMatchObject([
    { type: 'blob', bytes: 13, binary_omitted: true, blob: null },
  ]);
  await expect(
    page.getByText('Binary content omitted by resource safety policy'),
  ).toBeVisible();
  await expect(page.getByRole('tabpanel').locator('pre')).toHaveCount(0);
});

test('disable and re-enable an MCP server and rediscover its tool', async ({
  page,
}) => {
  const name = 'parcel-toggle';
  const uuid = await addPeer(page, name);
  await openApp(page, '/home/mcp?id=' + name);
  const toggle = page.locator('#mcp-enable-switch');
  const tool = page.getByText(/daily_shipping_status/).first();
  await expect(tool).toBeVisible();
  for (const enable of [false, true]) {
    const path = servers + '/' + name;
    const update = page.waitForResponse(
      (r) =>
        r.request().method() === 'PUT' && new URL(r.url()).pathname === path,
    );
    await toggle.click();
    expect((await (await update).json()).code).toBe(0);
    const { server } = await api(page.request, 'GET', path);
    expect(server).toMatchObject({ uuid, enable });
    if (enable) await waitForTool(page, name);
    else expect(server.runtime_info).toBeNull();
    await page.reload();
    await expect(toggle).toBeChecked({ checked: enable });
    await expect(tool).toBeVisible({ visible: enable });
  }
});

test('cancel then confirm MCP deletion without removing a neighboring server', async ({
  page,
}) => {
  const name = 'parcel-old';
  const other = 'parcel-keep';
  const uuid = await addPeer(page, name);
  const kept = await addPeer(page, other);
  await openApp(page, '/home/mcp?id=' + name);
  const remove = page.getByRole('button', { name: 'Delete', exact: true });
  const dialog = page.getByRole('dialog');
  await remove.click();
  await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  const ids = async () =>
    (await api(page.request, 'GET', servers)).servers.map(
      (s: { uuid: string }) => s.uuid,
    );
  const before = await ids();
  expect(before).toEqual(expect.arrayContaining([uuid, kept]));
  await remove.click();
  await dialog.getByRole('button', { name: 'Confirm Delete' }).click();
  await expect(page).toHaveURL('/home/mcp');
  expect((await ids()).sort()).toEqual(
    before.filter((id: string) => id !== uuid).sort(),
  );
  await page.goto('/home/mcp?id=' + other);
  await expect(page.getByText(/daily_shipping_status/).first()).toBeVisible();
  await waitForTool(page, other);
});

test('revoke a single plugin permission and keep other grants after reopening', async ({
  page,
  request,
}) => {
  const path = '/api/v1/plugins/e2e/agent-runner-qa/permissions';
  const read = async () =>
    (await api(request, 'GET', path)).permissions as Array<{
      id: string;
      granted: boolean;
    }>;
  const before = (await read())
    .filter((p) => p.granted)
    .map((p) => p.id)
    .sort();
  expect(before).toContain('bot.message.send');
  await openApp(page, '/home/extensions?id=e2e%2Fagent-runner-qa');
  const panel = page.getByRole('button', { name: /^Plugin permissions/ });
  await panel.click();
  const send = page.getByRole('checkbox', { name: /bot\.message\.send/ });
  await expect(send).toBeChecked();
  await send.uncheck();
  const refreshed = page.waitForResponse(
    (r) => r.request().method() === 'GET' && r.url().endsWith(path),
  );
  const result = page.waitForResponse(
    (r) => r.request().method() === 'PUT' && r.url().endsWith(path),
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  expect((await (await result).json()).code).toBe(0);
  expect((await (await refreshed).json()).code).toBe(0);
  await expect(send).not.toBeChecked();
  await page.reload();
  await panel.click();
  await expect(send).not.toBeChecked();
  expect(
    (await read())
      .filter((p) => p.granted)
      .map((p) => p.id)
      .sort(),
  ).toEqual(before.filter((id) => id !== 'bot.message.send'));
});

async function runDiscovery(page: Page, target: string) {
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' &&
        new URL(r.url()).pathname === servers + '/' + target + '/test',
    ),
    page.getByRole('button', { name: 'Test', exact: true }).click(),
  ]);
  const result = await response.json();
  expect(result.code).toBe(0);
  await expect(page.getByText('Test successful', { exact: true })).toBeVisible({
    timeout: 15000,
  });
  const task = await api(
    page.request,
    'GET',
    '/api/v1/system/tasks/' + result.data.task_id,
  );
  expect(task.runtime).toMatchObject({ done: true, exception: null });
  return response.request().postDataJSON();
}

test('discover tools on a draft MCP server without adding it to the workspace', async ({
  page,
}) => {
  const name = 'draft-shipping';
  await openApp(page, '/home/mcp?id=new');
  await page.locator('input[name="name"]').fill(name);
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await page.locator('input[name="url"]').fill(process.env.LANGBOT_MCP_PEER!);
  expect(await runDiscovery(page, '_')).toMatchObject({
    name,
    extra_args: { url: process.env.LANGBOT_MCP_PEER },
  });
  await expect(page.getByText(/daily_shipping_status/).first()).toBeVisible();
  const list = await api(page.request, 'GET', servers);
  expect(list.servers).not.toContainEqual(expect.objectContaining({ name }));
});

test('use the saved MCP connection for a clean form and a temporary one for edits', async ({
  page,
}) => {
  const name = 'discovery-mode';
  const uuid = await addPeer(page, name);
  const original = process.env.LANGBOT_MCP_PEER!;
  await openApp(page, '/home/mcp?id=' + name);
  const url = page.locator('input[name="url"]');
  await expect(url).toHaveValue(original);
  expect(await runDiscovery(page, name)).toEqual({});
  await expect(page.getByText('Test successful', { exact: true })).toBeHidden({
    timeout: 10000,
  });
  const draft = original + '?region=west';
  await url.fill(draft);
  expect(await runDiscovery(page, '_')).toMatchObject({
    name,
    extra_args: { url: draft },
  });
  await page.reload();
  await expect(url).toHaveValue(original);
  expect(
    (await api(page.request, 'GET', servers + '/' + name)).server,
  ).toMatchObject({ uuid, extra_args: { url: original } });
  await waitForTool(page, name);
});

test('cancel then confirm agent deletion and run the remaining agent', async ({
  page,
  request,
}) => {
  const target = await agent(request, 'Old queue');
  const other = await agent(request, 'Current queue');
  const root = '/api/v1/agents';
  const ids = async () =>
    (await api(request, 'GET', root)).agents
      .map((a: { uuid: string }) => a.uuid)
      .sort();
  const before = await ids();
  expect(before).toEqual(expect.arrayContaining([target, other]));
  await openApp(page, '/home/agents?id=' + target);
  const remove = page.getByRole('button', { name: 'Delete', exact: true });
  const dialog = page.getByRole('dialog', { name: 'Confirm Delete' });
  await remove.click();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toHaveCount(0);
  expect(await ids()).toEqual(before);
  await remove.click();
  await dialog.getByRole('button', { name: 'Confirm Delete' }).click();
  await expect(page).toHaveURL('/home/agents');
  expect(await ids()).toEqual(before.filter((id: string) => id !== target));
  const result = await api(request, 'POST', root + '/' + other + '/debug', {
    event_type: 'message.received',
    conversation_id: 'kept-agent',
    text: 'Check routing',
  });
  expect(result.final_text).toBe('Current queue: Check routing');
});

const processors = '/api/v1/agents';

async function runEcho(request: APIRequestContext, id: string, text: string) {
  const result = await api(request, 'POST', processors + '/' + id + '/debug', {
    event_type: 'message.received',
    conversation_id: 'desk-' + id,
    text,
  });
  return result.final_text as string;
}

test('create an agent in the UI and run its saved echo configuration', async ({
  page,
  request,
}) => {
  const name = 'Parcel sorting';
  await openApp(page, '/home/agents?id=new');
  await page.locator('[data-processor-kind="agent"]').click();
  const submit = page.getByRole('button', { name: 'Submit', exact: true });
  await expect(submit).toBeDisabled();
  const form = page.locator('#agent-create-form');
  await form.getByRole('combobox').click();
  await page.getByRole('option', { name: /QA Echo Runner/ }).click();
  await form.locator('input[name="name"]').fill(name);
  const [created] = await Promise.all([
    page.waitForResponse(
      (r) => r.request().method() === 'POST' && r.url().endsWith(processors),
    ),
    submit.click(),
  ]);
  const { code, data } = await created.json();
  expect(code).toBe(0);
  const id = data.uuid;
  await expect(page).toHaveURL('/home/agents?id=' + id);
  await page.reload();
  await expect(page.getByRole('heading', { name, level: 1 })).toHaveCount(1);
  expect(
    (await api(request, 'GET', processors + '/' + id)).agent,
  ).toMatchObject({
    name,
    kind: 'agent',
    config: {
      runner: { id: runner },
      runner_config: { [runner]: { prefix: 'e2e echo' } },
    },
  });
  expect(await runEcho(request, id, 'Parcel JD807')).toBe(
    'e2e echo: Parcel JD807',
  );
});

const openRuns = async (page: Page) => {
  await page.getByRole('tab', { name: 'Run logs', exact: true }).click();
  return page.getByTestId('agent-monitoring');
};

test('open a completed run and compare its raw events with the saved trace', async ({
  page,
  request,
}) => {
  const id = await agent(request, 'Returns desk');
  const other = await agent(request, 'Billing desk');
  const text = 'Return parcel QP912';
  expect(await runEcho(request, id, text)).toBe('Returns desk: ' + text);
  expect(await runEcho(request, other, 'Invoice BR507')).toBe(
    'Billing desk: Invoice BR507',
  );
  const path = processors + '/' + id + '/runs';
  const list = await api(request, 'GET', path);
  expect(list.items).toMatchObject([
    { status: 'completed', runner_id: runner },
  ]);
  const runId = list.items[0].run_id;
  const trace = await api(
    request,
    'GET',
    path + '/' + encodeURIComponent(runId) + '/events',
  );
  expect(trace.items.map((event: { type: string }) => event.type)).toEqual(
    expect.arrayContaining(['message.completed', 'run.completed']),
  );
  await openApp(page, '/home/agents?id=' + id);
  const log = await openRuns(page);
  const details = log.getByRole('region', { name: 'Execution steps' });
  await expect(
    details.getByText('Returns desk: ' + text, { exact: true }),
  ).toBeVisible();
  await details.getByRole('button', { name: 'Raw run events' }).click();
  const events = details.locator('pre').filter({ hasText: runId });
  await expect(events).toBeVisible();
  expect(JSON.parse(await events.innerText())).toMatchObject({
    run_id: runId,
    runner_id: runner,
    events: trace.items,
  });
  await expect(log).not.toContainText('Invoice BR507');
});

test('refresh agent history without replacing the selected run or draft', async ({
  page,
  request,
}) => {
  const id = await agent(request, 'Warehouse');
  await openApp(page, '/home/agents?id=' + id);
  const draft = page
    .getByRole('region', { name: 'Event Debug' })
    .getByRole('textbox', { name: 'Message content', exact: true });
  await draft.fill('Unsent query');
  const log = await openRuns(page);
  await expect(log.getByText(/No runs yet/)).toBeVisible();
  const refresh = log.getByRole('button', { name: 'Refresh Data' });
  const details = log.getByRole('region', { name: 'Execution steps' });
  const first = log.getByRole('button').filter({ hasText: 'Box 217' });
  const next = log.getByRole('button').filter({ hasText: 'Box 935' });
  expect(await runEcho(request, id, 'Box 217')).toBe('Warehouse: Box 217');
  await refresh.click();
  await expect(first).toHaveAttribute('aria-pressed', 'true');
  await expect(details).toContainText('Warehouse: Box 217');
  expect(await runEcho(request, id, 'Box 935')).toBe('Warehouse: Box 935');
  await refresh.click();
  await expect(next).toHaveAttribute('aria-pressed', 'false');
  await expect(first).toHaveAttribute('aria-pressed', 'true');
  await expect(details).toContainText('Warehouse: Box 217');
  await next.click();
  await expect(details).toContainText('Warehouse: Box 935');
  await expect(details).not.toContainText('Box 217');
  await page
    .getByRole('tab', { name: 'Configure & debug', exact: true })
    .click();
  await expect(draft).toHaveValue('Unsent query');
  expect(
    (await api(request, 'GET', processors + '/' + id + '/runs')).total,
  ).toBe(2);
});

test('debug an installed command with the selected processor settings', async ({
  page,
  request,
}) => {
  const { uuid } = await api(request, 'POST', processors, {
    name: 'Warehouse identity',
    kind: 'command_processor',
    component_ref: 'plugin:e2e/agent-runner-qa',
    parameters: { whoami: { identity: 'warehouse-west' } },
  });
  const path = processors + '/' + uuid;
  await openApp(page, '/home/agents?id=' + uuid);
  await page.getByRole('combobox', { name: 'Command', exact: true }).click();
  await page.getByRole('option', { name: /whoami$/ }).click();
  const [debug] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(path + '/debug')),
    page.getByRole('button', { name: 'Run command' }).click(),
  ]);
  expect(debug.request().postDataJSON()).toEqual({ text: 'whoami' });
  const result = (await debug.json()).data;
  expect(result).toMatchObject({
    command: 'whoami',
    status: 'completed',
    outputs: [{ text: 'plugin:warehouse-west' }],
  });
  await expect(
    page.getByText('plugin:warehouse-west', { exact: true }),
  ).toBeVisible();
  await page.reload();
  await page.getByRole('tab', { name: 'Run logs', exact: true }).click();
  await expect(
    page.getByText('plugin:warehouse-west', { exact: true }),
  ).toBeVisible();
  expect((await api(request, 'GET', path + '/runs')).items).toMatchObject([
    { run_id: result.run_id, status: 'completed' },
  ]);
});

test('filter and refresh the logs of the selected MCP server', async ({
  page,
}) => {
  const name = 'logging-peer';
  await addPeer(page, name);
  await openApp(page, '/home/mcp?id=' + name);
  const path = servers + '/' + name + '/logs';
  const logs = (level: string | null) =>
    page.waitForResponse((r) => {
      const url = new URL(r.url());
      return url.pathname === path && url.searchParams.get('level') === level;
    });
  const panel = page.getByRole('tabpanel', { name: 'Logs' });
  const [initial] = await Promise.all([
    logs(null),
    page.getByRole('tab', { name: 'Logs', exact: true }).click(),
  ]);
  // Remote MCP has no stdio logs. The UI also renders the empty state on
  // request errors, so require real successful responses on every read.
  expect(await initial.json()).toMatchObject({ code: 0, data: { logs: [] } });
  await panel.getByRole('switch', { name: 'Auto refresh' }).click();
  await panel.getByRole('combobox').click();
  const [filtered] = await Promise.all([
    logs('ERROR'),
    page.getByRole('option', { name: 'ERROR', exact: true }).click(),
  ]);
  expect(await filtered.json()).toMatchObject({ code: 0, data: { logs: [] } });
  const [manual] = await Promise.all([
    logs('ERROR'),
    panel.getByRole('button', { name: 'Refresh', exact: true }).click(),
  ]);
  expect(await manual.json()).toMatchObject({ code: 0, data: { logs: [] } });
  await expect(panel.getByText(/No logs yet/)).toBeVisible();
  await expect(
    panel.getByRole('switch', { name: 'Auto refresh' }),
  ).not.toBeChecked();
  await expect(panel.getByRole('combobox')).toHaveText('ERROR');
  await waitForTool(page, name);
});

async function previewWithoutPublishing(page: Page, item: string) {
  const endpoint = '/api/v1/space-share/' + item;
  const submissions: string[] = [];
  page.on('request', (r) => {
    if (new URL(r.url()).pathname === endpoint && r.method() === 'POST')
      submissions.push(r.method());
  });
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) => new URL(r.url()).pathname === endpoint + '/preview',
    ),
    page.getByRole('button', { name: 'Share to Space', exact: true }).click(),
  ]);
  const dialog = page.getByRole('dialog');
  await expect(
    dialog.getByText('LangBot Account required', { exact: true }),
  ).toBeVisible();
  await expect(
    dialog.getByRole('button', { name: 'Submit for review' }),
  ).toBeDisabled();
  await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(submissions).toEqual([]);
  return response;
}

test('preview the imported skill package without publishing or changing its revision', async ({
  page,
}) => {
  const name = 'customs-guide';
  const revision = await importOne(page, name);
  const response = await previewWithoutPublishing(page, 'skills/' + name);
  expect(response.status()).toBe(200);
  const { data } = await response.json();
  expect(data.revision).toBe(revision);
  expect(
    data.files.map((entry: { path: string }) => entry.path).sort(),
  ).toEqual(['SKILL.md', 'references/zones.txt']);
  const skill = (await api(page.request, 'GET', skills + '/' + name)).skill;
  expect(skill.revision).toBe(revision);
  expect(skill.instructions).toBe('Follow customs-guide.');
});

test('reject a private MCP server preview and leave the local tool connected', async ({
  page,
}) => {
  const name = 'private-dispatch';
  const uuid = await addPeer(page, name);
  await openApp(page, '/home/mcp?id=' + name);
  const response = await previewWithoutPublishing(page, 'mcp/' + name);
  expect(response.status()).toBe(400);
  expect((await response.json()).msg).toContain('public address');
  const { server } = await api(page.request, 'GET', servers + '/' + name);
  expect(server).toMatchObject({
    uuid,
    enable: true,
    extra_args: { url: process.env.LANGBOT_MCP_PEER },
  });
  await waitForTool(page, name);
});
