import { expect, test, type Page } from './observed';
import { api, apiUrl, openApp, restartCore, pipelineId } from './stack';
import { bots, createBot, reply } from './http-bot';

const path = '/api/v1/plugins/e2e/DeliveryDesk/config';
const url = '/home/extensions?id=e2e%2FDeliveryDesk';
const depot = (page: Page) => page.locator('input[name="depot"]');
const saved = async (page: Page) =>
  (await api(page.request, 'GET', path)).config.depot;

async function invite(owner: Page, developer: Page, email: string) {
  const { workspace } = await api(
    owner.request,
    'GET',
    '/api/v1/workspaces/current',
  );
  const invitation = await api(
    owner.request,
    'POST',
    `/api/v1/workspaces/${workspace.uuid}/invitations`,
    { email, role: 'developer' },
  );
  const password = crypto.randomUUID();
  await developer.addInitScript(() => {
    localStorage.setItem('langbot_language', 'en-US');
    localStorage.setItem('langbot_sidebar_guide_v1', 'completed');
    localStorage.setItem('langbot_pipeline_setup_guide_v1', 'completed');
    localStorage.setItem('langbot_bot_detail_guide_v1', 'completed');
  });
  await developer.goto('/invitations/accept#token=' + invitation.token);
  await developer.locator('#invite-email').fill(email);
  await developer.locator('#invite-password').fill(password);
  await developer.locator('#invite-password-confirm').fill(password);
  await developer
    .getByRole('button', { name: 'Create account and accept' })
    .click();
  await expect(developer).toHaveURL(/\/login\?invitation=1$/);
  await developer.getByPlaceholder('Enter email address').fill(email);
  await developer.getByPlaceholder('Enter password').fill(password);
  await developer.getByRole('button', { name: 'Login with password' }).click();
  await expect(developer).toHaveURL(/\/home/);
}

type Resource = 'provider' | 'base' | 'workflow' | 'schedule';

async function createResource(p: Page, kind: Resource, name: string) {
  const paths = {
    provider: '/api/v1/provider/providers',
    base: '/api/v1/knowledge/bases',
    workflow: '/api/v1/workflows',
    schedule: '/api/v1/schedules',
  };
  const root = paths[kind];
  const data =
    kind === 'provider'
      ? {
          requester: 'openai-chat-completions',
          base_url: process.env.LANGBOT_EDIT_PROVIDER_URL,
          api_keys: ['fixture'],
        }
      : kind === 'base'
        ? { knowledge_engine_plugin_id: 'langbot-team/LangRAG' }
        : kind === 'workflow'
          ? {
              graph: {
                nodes: [
                  {
                    id: 'start',
                    type: 'start',
                    name: 'Start',
                    config: { type: 'message' },
                  },
                  {
                    id: 'answer',
                    type: 'reply',
                    name: 'Answer',
                    config: { text: 'Lobby' },
                  },
                ],
                edges: [{ from: 'start', to: 'answer' }],
              },
            }
          : {
              schedule_type: 'interval',
              interval_seconds: 86400,
              action_spec: {
                type: 'bot_message',
                bot_uuid: await createBot(p.request, 'Schedule target'),
                target: { target_type: 'group', target_id: '751' },
                message_chain: [{ type: 'Plain', text: 'Dispatch' }],
              },
            };
  const created = await api(p.request, 'POST', root, { name, ...data });
  const id = kind === 'workflow' ? created.workflow.uuid : created.uuid;
  expect(id).toBeTruthy();
  return { id, path: root + '/' + id };
}

async function openEditor(
  p: Page,
  kind: Resource,
  id: string,
  name: string,
  owner: boolean,
) {
  const url = {
    provider: '/home/bots?action=showModelSettings',
    base: '/home/knowledge?id=' + id,
    workflow: '/home/workflows?id=' + id,
    schedule: '/home/schedules',
  }[kind];
  if (owner) await openApp(p, url);
  else await p.goto(url);
  if (kind === 'provider')
    await p
      .locator('[data-slot="card"]')
      .filter({ hasText: name })
      .locator('button:has(svg.lucide-settings)')
      .click();
  if (kind === 'base')
    await p.getByRole('button', { name: 'Knowledge base settings' }).click();
  if (kind === 'workflow')
    await p.getByRole('button', { name: 'Edit basic information' }).click();
  if (kind === 'schedule') {
    await p
      .getByTestId('schedule-row')
      .filter({ hasText: name })
      .getByRole('button', { name: 'More' })
      .click();
    await p.getByRole('menuitem', { name: 'Edit', exact: true }).click();
  }
  const dialog = p.getByRole('dialog', {
    name: {
      provider: 'Edit Provider',
      base: 'Knowledge base settings',
      workflow: 'Edit basic information',
      schedule: 'Edit schedule',
    }[kind],
    exact: true,
  });
  const input =
    kind === 'workflow'
      ? dialog.locator('#entity-basic-name')
      : kind === 'schedule'
        ? dialog.getByLabel('Name', { exact: true })
        : dialog.locator('input[name="name"]');
  await expect(input).toHaveValue(name, { timeout: 15000 });
  return {
    input,
    save: async (path: string, keyboard = false) => {
      const submit = dialog.getByRole('button', { name: 'Save', exact: true });
      await expect(submit).toBeEnabled();
      const [response] = await Promise.all([
        p.waitForResponse(
          (r) =>
            r.request().method() === 'PUT' &&
            new URL(r.url()).pathname === path,
        ),
        keyboard ? submit.press('Enter') : submit.click(),
      ]);
      return response.status();
    },
  };
}

async function competingEdits(page: Page, other: Page, kind: Resource) {
  try {
    const name = 'Original ' + kind;
    const { id, path } = await createResource(page, kind, name);
    await invite(page, other, kind + '-concurrent@langbot.test');
    const read = async () => {
      const data = await api(page.request, 'GET', path);
      return (kind === 'schedule' ? data : data[kind]).name;
    };
    const [left, right] = await Promise.all([
      openEditor(page, kind, id, name, true),
      openEditor(other, kind, id, name, false),
    ]);
    await left.input.fill('East ' + kind);
    await right.input.fill('West ' + kind);
    expect(await left.save(path)).toBe(200);
    expect(await read()).toBe('East ' + kind);
    const status = await right.save(path);
    expect({ status, name: await read() }).toEqual({
      status: 409,
      name: 'East ' + kind,
    });
    await expect(right.input).toHaveValue('West ' + kind);
    await other.reload();
    const retry = await openEditor(other, kind, id, 'East ' + kind, false);
    await retry.input.fill('Reviewed ' + kind);
    expect(await retry.save(path)).toBe(200);
    expect(await read()).toBe('Reviewed ' + kind);
  } finally {
    await other.close();
  }
}
test('two accounts editing one model provider cannot silently replace a newer name', async ({
  page,
  browser,
}) => {
  await competingEdits(page, await browser.newPage(), 'provider');
});
test('two accounts editing one knowledge base cannot silently replace a newer name', async ({
  page,
  browser,
}) => {
  await competingEdits(page, await browser.newPage(), 'base');
});
test('two accounts editing one workflow cannot silently replace a newer name', async ({
  page,
  browser,
}) => {
  await competingEdits(page, await browser.newPage(), 'workflow');
});
test('two accounts editing one schedule cannot silently replace a newer name', async ({
  page,
  browser,
}) => {
  await competingEdits(page, await browser.newPage(), 'schedule');
});

async function tabRace(page: Page, kind: Resource) {
  const other = await page.context().newPage();
  try {
    const name = 'Race ' + kind;
    const { path, id } = await createResource(page, kind, name);
    const tabs = await Promise.all(
      [page, other].map((p) => openEditor(p, kind, id, name, true)),
    );
    const values = ['First ' + kind, 'Second ' + kind];
    await Promise.all(tabs.map((tab, i) => tab.input.fill(values[i])));
    const statuses = await Promise.all(tabs.map((tab) => tab.save(path)));
    expect([...statuses].sort()).toEqual([200, 409]);
    const data = await api(page.request, 'GET', path);
    const winning = values[statuses.indexOf(200)];
    expect((kind === 'schedule' ? data : data[kind]).name).toBe(winning);
    const loser = statuses.indexOf(409);
    await expect(tabs[loser].input).toHaveValue(values[loser]);
    if (kind === 'workflow') {
      const { versions } = await api(page.request, 'GET', path + '/versions');
      expect(versions.map((version: { name: string }) => version.name)).toEqual(
        [winning, name],
      );
    }
  } finally {
    await other.close();
  }
}

test('two tabs saving the same provider admit exactly one writer', async ({
  page,
}) => {
  await tabRace(page, 'provider');
});
test('two tabs saving the same knowledge base admit exactly one writer', async ({
  page,
}) => {
  await tabRace(page, 'base');
});
test('two tabs saving the same workflow record only the winning version', async ({
  page,
}) => {
  await tabRace(page, 'workflow');
});
test('two tabs saving the same schedule admit exactly one writer', async ({
  page,
}) => {
  await tabRace(page, 'schedule');
});

test('replaying a provider save after losing the response cannot revert a newer endpoint', async ({
  page,
}) => {
  const name = 'Lost acknowledgement';
  const { path, id } = await createResource(page, 'provider', name);
  const editor = await openEditor(page, 'provider', id, name, true);
  await editor.input.fill('Accepted once');
  // Discard only the response. Core must actually process the first PUT.
  await page.route(
    '**' + path,
    async (route) => {
      if (route.request().method() !== 'PUT') return route.continue();
      const response = await route.fetch();
      expect(response.status()).toBe(200);
      await route.abort('connectionreset');
    },
    { times: 1 },
  );
  const failed = page.waitForEvent(
    'requestfailed',
    (r) => r.method() === 'PUT' && r.url().endsWith(path),
  );
  await page
    .getByRole('dialog', { name: 'Edit Provider', exact: true })
    .getByRole('button', { name: 'Save', exact: true })
    .click();
  await failed;
  const read = async () => (await api(page.request, 'GET', path)).provider;
  expect((await read()).name).toBe('Accepted once');
  const base_url = process.env.LANGBOT_EDIT_PROVIDER_URL + '/updated';
  await api(page.request, 'PUT', path, { base_url });
  expect(await editor.save(path)).toBe(409);
  expect(await read()).toMatchObject({ name: 'Accepted once', base_url });
});

test('a pending schedule draft cannot undo a pause and cannot recreate a deleted task', async ({
  page,
}) => {
  const name = 'Paused while editing';
  const { path, id } = await createResource(page, 'schedule', name);
  const editor = await openEditor(page, 'schedule', id, name, true);
  await editor.input.fill('Uncommitted');
  await api(page.request, 'POST', path + '/pause', {});
  expect(await editor.save(path)).toBe(409);
  expect(await api(page.request, 'GET', path)).toMatchObject({
    name,
    status: 'paused',
    manual_paused: true,
    next_run_at: null,
  });
  await expect(editor.input).toHaveValue('Uncommitted');
  await api(page.request, 'POST', path + '/archive', {});
  expect((await api(page.request, 'DELETE', path)).deleted).toBe(true);
  expect(await editor.save(path)).toBe(404);
  // The response event precedes rendering the error and re-enabling Save.
  await expect(
    page.getByText('Schedule not found', { exact: true }),
  ).toBeVisible();
  await expect(editor.input).toHaveValue('Uncommitted');
  const replacement = await createResource(page, 'schedule', name);
  expect(replacement.id).not.toBe(id);
  expect(await editor.save(path, true)).toBe(404);
  await expect(editor.input).toHaveValue('Uncommitted');
  expect((await api(page.request, 'GET', replacement.path)).name).toBe(name);
});

test('a stale knowledge base form cannot overwrite retrieval metadata after an independent edit', async ({
  page,
}) => {
  const name = 'Catalog notes';
  const { path, id } = await createResource(page, 'base', name);
  const editor = await openEditor(page, 'base', id, name, true);
  await editor.input.fill('Stale label');
  await api(page.request, 'PUT', path, {
    description: 'New retrieval instructions',
  });
  expect(await editor.save(path)).toBe(409);
  await expect(editor.input).toHaveValue('Stale label');
  expect((await api(page.request, 'GET', path)).base).toMatchObject({
    name,
    description: 'New retrieval instructions',
  });
});

test('an open workflow cannot overwrite a newer graph or append phantom history', async ({
  page,
}) => {
  const name = 'Saved graph';
  const { path, id } = await createResource(page, 'workflow', name);
  const editor = await openEditor(page, 'workflow', id, name, true);
  await editor.input.fill('Draft name');
  const read = async () => (await api(page.request, 'GET', path)).workflow;
  const { graph } = await read();
  graph.nodes.find((node: { id: string }) => node.id === 'answer').config.text =
    'New reply';
  await api(page.request, 'PUT', path, { graph });
  const history = async () =>
    (await api(page.request, 'GET', path + '/versions')).versions;
  const before = await history();
  expect(await editor.save(path)).toBe(409);
  expect(await history()).toEqual(before);
  expect(await read()).toMatchObject({ name, graph });
  await expect(editor.input).toHaveValue('Draft name');
});

test('a workflow restore confirmation cannot replace edits saved after opening history', async ({
  page,
}) => {
  const name = 'Restore snapshot';
  const { path, id } = await createResource(page, 'workflow', name);
  await api(page.request, 'PUT', path, { name: 'Current label' });
  await openApp(page, '/home/workflows?id=' + id);
  const header = page.locator('header').first();
  await expect(header).toContainText('Current label');
  await header.getByRole('button', { name: 'More', exact: true }).click();
  await page
    .getByRole('menuitem', { name: 'Version history', exact: true })
    .click();
  const history = page.getByRole('dialog', { name: 'Version history' });
  await history
    .getByRole('listitem')
    .filter({ hasText: name })
    .getByRole('button', { name: 'Restore' })
    .click();
  const confirm = page.getByRole('alertdialog', { name: 'Restore v1?' });
  await expect(confirm).toBeVisible();
  await api(page.request, 'PUT', path, { name: 'Latest label' });
  const [result] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(path + '/versions/1/restore')),
    confirm.getByRole('button', { name: 'Restore' }).click(),
  ]);
  const current = (await api(page.request, 'GET', path)).workflow;
  expect({ status: result.status(), name: current.name }).toEqual({
    status: 409,
    name: 'Latest label',
  });
  expect(
    (await api(page.request, 'GET', path + '/versions')).versions,
  ).toHaveLength(3);
});

async function editTogether(owner: Page, developer: Page, email: string) {
  await invite(owner, developer, email);
  const initial = (await saved(owner)) ?? 'Arrival';
  await Promise.all([openApp(owner, url), developer.goto(url)]);
  for (const editor of [owner, developer])
    await expect(depot(editor)).toHaveValue(initial, { timeout: 25000 });
}

async function submit(page: Page) {
  const [resp] = await Promise.all([
    page.waitForResponse(
      (r) => r.request().method() === 'PUT' && r.url().endsWith(path),
    ),
    page.getByRole('button', { name: 'Save Config', exact: true }).click(),
  ]);
  return resp.status();
}

async function verifyLiveDepot(page: Page, expected: string) {
  const detail = '/api/v1/plugins/e2e/DeliveryDesk';
  await expect
    .poll(async () => (await api(page.request, 'GET', detail)).plugin.status, {
      timeout: 30_000,
    })
    .toBe('initialized');
  const { installation_uuid } = await api(
    page.request,
    'GET',
    detail + '/permissions',
  );
  const response = await page.request.post(
    apiUrl + '/plugins/webhooks/' + installation_uuid + '/parcel/verify',
    { data: { order: 'verify' } },
  );
  expect(response.status()).toBe(200);
  expect(await response.json()).toMatchObject({ depot: expected });
}

async function checkRename(
  owner: Page,
  developer: Page,
  kind: 'bot' | 'pipeline',
) {
  const id =
    kind === 'bot' ? await createBot(owner.request, 'Dispatch') : pipelineId;
  const endpoint = (kind === 'bot' ? bots : '/api/v1/pipelines') + '/' + id;
  const route = '/home/' + kind + 's?id=' + id;
  try {
    await invite(owner, developer, kind + '@langbot.test');
    await owner.addInitScript(() =>
      localStorage.setItem('langbot_bot_detail_guide_v1', 'completed'),
    );
    await Promise.all([openApp(owner, route), developer.goto(route)]);
    const edit = async (p: Page) =>
      p
        .getByRole('button', { name: 'Edit basic information' })
        .click({ timeout: 15000 });
    await Promise.all([edit(owner), edit(developer)]);
    const name = 'East ' + kind;
    const draft = developer.locator('#entity-basic-description');
    await owner.locator('#entity-basic-name').fill(name);
    await draft.fill('West team');
    const save = async (p: Page) => {
      const [response] = await Promise.all([
        p.waitForResponse(
          (r) => r.request().method() === 'PUT' && r.url().endsWith(endpoint),
        ),
        p
          .getByRole('dialog')
          .getByRole('button', { name: 'Save', exact: true })
          .click(),
      ]);
      return response.status();
    };
    const read = async () => (await api(owner.request, 'GET', endpoint))[kind];
    expect(await save(owner)).toBe(200);
    expect((await read()).name).toBe(name);
    const status = await save(developer);
    expect({ status, name: (await read()).name }).toEqual({
      status: 409,
      name,
    });
    await expect(draft).toHaveValue('West team');
    await expect(
      developer.getByRole('dialog').getByRole('alert'),
    ).toContainText('Settings changed');
    await developer.reload();
    await edit(developer);
    await expect(developer.locator('#entity-basic-name')).toHaveValue(name);
    await draft.fill('West team');
    expect(await save(developer)).toBe(200);
    expect(await read()).toMatchObject({ name, description: 'West team' });
  } finally {
    await developer.close();
  }
}

test('a stale skill toggle cannot restore a plugin preference changed by another editor', async ({
  page,
  browser,
}) => {
  const other = await browser.newPage();
  try {
    const root = '/api/v1/pipelines/' + pipelineId;
    const id = (await api(page.request, 'POST', root + '/copy', {})).uuid;
    const endpoint = '/api/v1/pipelines/' + id + '/extensions';
    const route = '/home/pipelines?id=' + id;
    const read = () => api(page.request, 'GET', endpoint);
    const initial = await read();
    await invite(page, other, 'tool-editor@langbot.test');
    await Promise.all([openApp(page, route), other.goto(route)]);
    const open = async (p: Page) => {
      await p.getByTestId('chat-manage-tools').click();
      await expect(p.locator('#enable-all-plugins')).toBeChecked({
        checked: initial.enable_all_plugins,
      });
    };
    await Promise.all([open(page), open(other)]);
    const toggle = async (p: Page, key: string) => {
      const [r] = await Promise.all([
        p.waitForResponse(
          (r) => r.request().method() === 'PUT' && r.url().endsWith(endpoint),
        ),
        p.locator('#enable-all-' + key).click(),
      ]);
      return r.status();
    };
    expect(await toggle(page, 'plugins')).toBe(200);
    expect((await read()).enable_all_plugins).toBe(!initial.enable_all_plugins);
    const status = await toggle(other, 'skills');
    const actual = await read();
    expect({
      status,
      plugins: actual.enable_all_plugins,
      skills: actual.enable_all_skills,
    }).toEqual({
      status: 409,
      plugins: !initial.enable_all_plugins,
      skills: initial.enable_all_skills,
    });
    await expect(other.locator('#enable-all-plugins')).toBeChecked({
      checked: !initial.enable_all_plugins,
    });
    await expect(other.locator('#enable-all-skills')).toBeChecked({
      checked: initial.enable_all_skills,
    });
    expect(await toggle(other, 'skills')).toBe(200);
    expect(await read()).toMatchObject({
      enable_all_plugins: !initial.enable_all_plugins,
      enable_all_skills: !initial.enable_all_skills,
    });
  } finally {
    await other.close();
  }
});

test('a stale runner form cannot undo a rename or change live replies', async ({
  page,
  browser,
}) => {
  const other = await browser.newPage();
  try {
    const id = (
      await api(
        page.request,
        'POST',
        '/api/v1/pipelines/' + pipelineId + '/copy',
        {},
      )
    ).uuid;
    const route = '/home/pipelines?id=' + id;
    const path = '/api/v1/pipelines/' + id;
    await invite(page, other, 'runner-editor@langbot.test');
    await Promise.all([openApp(page, route), other.goto(route)]);
    const prefix = (p: Page) =>
      p
        .getByRole('region', { name: 'Configuration', exact: true })
        .getByRole('textbox');
    for (const p of [page, other])
      await expect(prefix(p)).toHaveValue('e2e echo');
    await prefix(other).fill('Stale reply');
    await page.getByRole('button', { name: 'Edit basic information' }).click();
    await page.locator('#entity-basic-name').fill('East warehouse');
    const submit = async (p: Page, dialog = false) => {
      const [r] = await Promise.all([
        p.waitForResponse(
          (r) => r.request().method() === 'PUT' && r.url().endsWith(path),
        ),
        (dialog ? p.getByRole('dialog') : p)
          .getByRole('button', { name: 'Save', exact: true })
          .click(),
      ]);
      return r.status();
    };
    expect(await submit(page, true)).toBe(200);
    await prefix(page).fill('East reply');
    expect(await submit(page)).toBe(200);
    expect(await submit(other)).toBe(409);
    await expect(prefix(other)).toHaveValue('Stale reply');
    expect((await api(page.request, 'GET', path)).pipeline.name).toBe(
      'East warehouse',
    );
    const bot = await createBot(page.request, 'Runner check', id);
    expect(await reply(page.request, bot, '714', 'check')).toBe(
      'East reply: check',
    );
  } finally {
    await other.close();
  }
});

test('a stale bot routing form cannot redirect live messages after a rename', async ({
  page,
  browser,
}) => {
  const other = await browser.newPage();
  try {
    const bot = await createBot(page.request, 'Warehouse bot');
    const target = (
      await api(
        page.request,
        'POST',
        '/api/v1/pipelines/' + pipelineId + '/copy',
        {},
      )
    ).uuid;
    const path = '/api/v1/pipelines/' + target;
    const { config } = (await api(page.request, 'GET', path)).pipeline;
    config.ai.runner_config[config.ai.runner.id].prefix = 'Redirected';
    await api(page.request, 'PUT', path, { name: 'Other depot', config });
    const route = '/home/bots?id=' + bot;
    await invite(page, other, 'route-editor@langbot.test');
    await page.addInitScript(() =>
      localStorage.setItem('langbot_bot_detail_guide_v1', 'completed'),
    );
    await Promise.all([openApp(page, route), other.goto(route)]);
    const routing = other.locator('[data-guide="bot-routing"]');
    await routing.getByTestId('route-summary').click();
    const name = (
      await api(page.request, 'GET', '/api/v1/pipelines/' + pipelineId)
    ).pipeline.name;
    await routing.getByRole('combobox').filter({ hasText: name }).click();
    await other.getByRole('option', { name: /Other depot/ }).click();
    await page.getByRole('button', { name: 'Edit basic information' }).click();
    await page.locator('#entity-basic-name').fill('Warehouse dispatch');
    await page
      .getByRole('dialog')
      .getByRole('button', { name: 'Save', exact: true })
      .click();
    await expect(
      page.getByRole('heading', { name: 'Warehouse dispatch' }),
    ).toBeVisible();
    const [r] = await Promise.all([
      other.waitForResponse(
        (r) =>
          r.request().method() === 'PUT' && r.url().endsWith(bots + '/' + bot),
      ),
      other.getByRole('button', { name: /^Save(?: and enable)?$/ }).click(),
    ]);
    expect(r.status()).toBe(409);
    await expect(
      routing.getByRole('combobox').filter({ hasText: 'Other depot' }),
    ).toBeVisible();
    expect((await api(page.request, 'GET', bots + '/' + bot)).bot.name).toBe(
      'Warehouse dispatch',
    );
    expect(await reply(page.request, bot, '715', 'check')).toBe(
      'e2e echo: check',
    );
  } finally {
    await other.close();
  }
});

test('bot description edits cannot undo a concurrent rename', async ({
  page,
  browser,
}) => {
  await checkRename(page, await browser.newPage(), 'bot');
});
test('pipeline description edits cannot undo a concurrent rename', async ({
  page,
  browser,
}) => {
  await checkRename(page, await browser.newPage(), 'pipeline');
});

test('a stale developer draft cannot overwrite the owner and survives the conflict', async ({
  page,
  browser,
}) => {
  const other = await browser.newPage();
  try {
    await editTogether(page, other, 'later@langbot.test');
    await depot(page).fill('East desk');
    await depot(other).fill('West desk');
    expect(await submit(page)).toBe(200);
    expect(await saved(page)).toBe('East desk');
    const status = await submit(other);
    expect({ status, persisted: await saved(page) }).toEqual({
      status: 409,
      persisted: 'East desk',
    });
    await expect(depot(other)).toHaveValue('West desk');
    await expect(
      other.getByRole('alert').filter({ hasText: 'Settings changed' }),
    ).toBeVisible();
    await expect(
      other.getByRole('button', { name: 'Save Config', exact: true }),
    ).toBeDisabled();
    await other
      .getByRole('button', { name: 'Discard draft and reload' })
      .click();
    await expect(depot(other)).toHaveValue('East desk', { timeout: 25000 });
    await depot(other).fill('Reviewed desk');
    expect(await submit(other)).toBe(200);
    expect(await saved(page)).toBe('Reviewed desk');
    await depot(other).fill('Final desk');
    expect(await submit(other)).toBe(200);
    expect(await saved(page)).toBe('Final desk');
    await verifyLiveDepot(page, 'Final desk');
  } finally {
    await other.close();
  }
});

test('concurrent plugin saves have one winner and preserve its value after restart', async ({
  page,
  browser,
}) => {
  const other = await browser.newPage();
  try {
    await editTogether(page, other, 'parallel@langbot.test');
    const values = ['North desk', 'South desk'];
    await depot(page).fill(values[0]);
    await depot(other).fill(values[1]);
    const statuses = await Promise.all([submit(page), submit(other)]);
    const persisted = await saved(page);
    expect([...statuses].sort(), 'stored value ' + persisted).toEqual([
      200, 409,
    ]);
    expect(persisted).toBe(values[statuses.indexOf(200)]);
    const loser = statuses.indexOf(409);
    await expect(depot([page, other][loser])).toHaveValue(values[loser]);
    await expect(
      [page, other][loser]
        .getByRole('alert')
        .filter({ hasText: 'Settings changed' }),
    ).toBeVisible();
    await page.goto('about:blank');
    await other.goto('about:blank');
    // Verify the winning worker before testing durability across a clean restart.
    await verifyLiveDepot(page, persisted);
    await restartCore();
    await page.goto(url);
    await expect(depot(page)).toHaveValue(persisted, { timeout: 25000 });
    expect(await saved(page)).toBe(persisted);
    await verifyLiveDepot(page, persisted);
  } finally {
    await other.close();
  }
});
