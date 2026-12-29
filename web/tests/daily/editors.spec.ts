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
