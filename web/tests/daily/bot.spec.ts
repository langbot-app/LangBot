import { createHmac } from 'node:crypto';
import {
  type APIRequestContext,
  expect,
  type Page,
  test,
} from '@playwright/test';
import { api, apiUrl, openApp, pipelineId, restartCore } from './stack';

const bots = '/api/v1/platform/bots';
const inboundSecret = 'daily-test-only';

test.beforeEach(async ({ page }) => {
  page.setDefaultTimeout(12_000);
  await page.addInitScript(() => {
    localStorage.setItem('langbot_bot_detail_guide_v1', 'completed');
  });
});

async function createBot(request: APIRequestContext, name: string) {
  const result = await api(request, 'POST', bots, {
    name,
    adapter: 'http_bot',
    enable: true,
    adapter_config: {
      inbound_secret: inboundSecret,
      signature_required: true,
      callback_timeout: 3,
      callback_url: 'http://127.0.0.1:9/unused',
    },
    event_bindings: [
      {
        id: 'reply',
        event_pattern: 'message.received',
        target_type: 'pipeline',
        target_uuid: pipelineId,
      },
    ],
  });
  return result.uuid as string;
}

async function send(
  request: APIRequestContext,
  bot: string,
  session: string,
  text: string,
  key?: string,
) {
  const body = JSON.stringify({
    session_id: session,
    session_type: 'person',
    sender: { name: `Contact ${session}` },
    message: [{ type: 'Plain', text }],
  });
  const timestamp = Math.floor(Date.now() / 1000).toString();
  const signature = createHmac('sha256', inboundSecret)
    .update(`${timestamp}.${body}`)
    .digest('hex');
  return request.post(`${apiUrl}/bots/${bot}/sync`, {
    data: body,
    headers: {
      'Content-Type': 'application/json',
      'X-LB-Timestamp': timestamp,
      'X-LB-Signature': `sha256=${signature}`,
      ...(key ? { 'X-LB-Idempotency-Key': key } : {}),
    },
  });
}

async function reply(
  request: APIRequestContext,
  bot: string,
  session: string,
  text: string,
) {
  const response = await send(request, bot, session, text);
  expect(response.status()).toBe(200);
  const body = await response.json();
  expect(body.code).toBe(0);
  expect(body.data.session_id).toBe(session);
  expect(body.data.reply_to).toBeTruthy();
  expect(body.data.message).toEqual([
    { type: 'Plain', text: expect.any(String) },
  ]);
  return body.data.message[0].text as string;
}

async function save(page: Page, bot: string) {
  const button = page.getByRole('button', { name: /^Save(?: and enable)?$/ });
  const saved = page.waitForResponse(
    (res) =>
      res.url().endsWith(`${bots}/${bot}`) && res.request().method() === 'PUT',
  );
  await button.click();
  expect((await (await saved).json()).code).toBe(0);
  await expect(button).toBeDisabled();
}

async function expectTurns(
  request: APIRequestContext,
  bot: string,
  sessions: string[],
) {
  // A sync reply can precede the monitoring write. Require one completed
  // user/assistant pair per accepted turn, including duplicate-session turns.
  type Message = {
    bot_id: string;
    session_id: string;
    role: string;
    status: string;
    event_id: string;
  };
  const expected = sessions.map((id) => `person_${id}`).sort();
  await expect
    .poll(
      async () => {
        const rows: Message[] = (
          await api(request, 'GET', `/api/v1/monitoring/messages?botId=${bot}`)
        ).messages;
        const accepted = rows.filter((row) => row.role === 'user');
        const replies = rows.filter((row) => row.role === 'assistant');
        return {
          count: rows.length,
          eventCount: new Set(accepted.map((row) => row.event_id)).size,
          users: accepted.map((row) => row.session_id).sort(),
          replies: replies.map((row) => row.session_id).sort(),
          paired: accepted.every(
            (user) =>
              user.event_id &&
              replies.filter(
                (answer) =>
                  user.event_id === answer.event_id &&
                  user.session_id === answer.session_id,
              ).length === 1,
          ),
          success: rows.every(
            (row) => row.bot_id === bot && row.status === 'success',
          ),
        };
      },
      { timeout: 10_000 },
    )
    .toEqual({
      count: sessions.length * 2,
      eventCount: sessions.length,
      users: expected,
      replies: expected,
      paired: true,
      success: true,
    });
}

test('create a disabled HTTP bot, correct an invalid name, rename and remove it', async ({
  page,
  request,
}) => {
  await openApp(page, '/home/bots?id=new');
  await page
    .getByTestId('adapter-gallery')
    .getByRole('button', { name: /HTTP Bot/ })
    .click();
  const name = page.locator('input[name="name"]');
  const submit = page.getByRole('button', { name: 'Submit', exact: true });
  await name.fill('');
  await submit.click();
  await expect(page.getByText('Bot name cannot be empty')).toBeVisible();
  await name.fill('Draft support');
  await submit.click();
  await expect(page).toHaveURL(/\/home\/bots\?id=[a-f0-9-]{36}$/);
  const bot = new URL(page.url()).searchParams.get('id')!;
  await expect(page.locator('#bot-enable-switch')).not.toBeChecked();
  await page.getByRole('button', { name: 'Edit basic information' }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Name').fill('Support 北区');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(
    page.getByRole('heading', { name: 'Support 北区' }),
  ).toBeVisible();
  await page.reload();
  await expect(
    page.getByRole('heading', { name: 'Support 北区' }),
  ).toBeVisible();
  const read = await api(request, 'GET', `${bots}/${bot}`);
  expect(read.bot).toMatchObject({ name: 'Support 北区', enable: false });
  await page
    .getByRole('button', { name: 'Delete', exact: true })
    .filter({ hasText: 'Delete' })
    .click();
  await dialog.getByRole('button', { name: 'Confirm Delete' }).click();
  await expect(page).toHaveURL(/\/home\/bots$/);
  const list = (await api(request, 'GET', bots)).bots as { uuid: string }[];
  expect(list.map((b) => b.uuid)).not.toContain(bot);
});

test('disable a bot and restore delivery without replaying the rejected turn', async ({
  page,
  request,
}) => {
  const bot = await createBot(request, 'Toggle support');
  await openApp(page, `/home/bots?id=${bot}`);
  const toggle = page.locator('#bot-enable-switch');
  // The UI is optimistic and the DB can commit before the running adapter
  // is installed. Wait for the apply response before sending the next turn.
  async function setEnabled(value: boolean) {
    const applied = page.waitForResponse(
      (res) =>
        res.url().endsWith(`${bots}/${bot}`) &&
        res.request().method() === 'PUT',
    );
    await toggle.click();
    expect((await (await applied).json()).code).toBe(0);
    await expect(toggle).toBeChecked({ checked: value });
  }
  await expect(toggle).toBeChecked();
  await setEnabled(false);
  const enabled = async () =>
    (await api(request, 'GET', `${bots}/${bot}`)).bot.enable;
  await expect.poll(enabled).toBe(false);
  const rejected = await send(request, bot, '501', 'offline');
  // The enabled-to-disabled transition unregisters the webhook.
  expect(rejected.status()).toBe(404);
  expect(await rejected.json()).toMatchObject({ error: 'Bot not found' });
  await page.reload();
  await expect(toggle).not.toBeChecked();
  await setEnabled(true);
  await expect.poll(enabled).toBe(true);
  expect(await reply(request, bot, '501', 'online')).toEqual(
    'e2e echo: online',
  );
  await expectTurns(request, bot, ['501']);
});

test('retain a changed route after Core restart without redirecting the neighboring bot', async ({
  page,
  request,
}) => {
  const target = (
    await api(request, 'POST', `/api/v1/pipelines/${pipelineId}/copy`, {})
  ).uuid;
  const path = `/api/v1/pipelines/${target}`;
  const config = (await api(request, 'GET', path)).pipeline.config;
  config.ai.runner_config[config.ai.runner.id].prefix = 'routed';
  await api(request, 'PUT', path, { name: 'Escalations', config });
  const bot = await createBot(request, 'Reroute support');
  const control = await createBot(request, 'Keep support');
  expect(await reply(request, bot, '502', 'before')).toEqual(
    'e2e echo: before',
  );
  await openApp(page, `/home/bots?id=${bot}`);
  const originalName = (
    await api(request, 'GET', `/api/v1/pipelines/${pipelineId}`)
  ).pipeline.name;
  const routing = page.locator('[data-guide="bot-routing"]');
  const summary = routing.getByTestId('route-summary');
  await expect(summary).toContainText(originalName);
  await summary.click();
  await routing.getByRole('combobox').filter({ hasText: originalName }).click();
  await page.getByRole('option', { name: /Escalations/ }).click();
  await save(page, bot);
  expect(await reply(request, bot, '502', 'applied')).toEqual(
    'routed: applied',
  );
  await expectTurns(request, bot, ['502', '502']);
  await restartCore();
  await page.reload();
  await expect(summary).toContainText('Escalations');
  expect(await reply(request, bot, '502', 'after')).toEqual('routed: after');
  expect(await reply(request, control, '502', 'control')).toEqual(
    'e2e echo: control',
  );
});

test('block a single private chat, keep its neighbor active and undo the block', async ({
  page,
  request,
}) => {
  const bot = await createBot(request, 'Block one chat');
  await openApp(page, `/home/bots?id=${bot}`);
  const tab = page.getByRole('tab', { name: 'Message policy' });
  await tab.click();
  const row = page.locator('[data-policy-setting="access-control"]');
  await row.getByRole('button').first().click();
  await row.getByRole('radio', { name: 'Block some chats' }).click();
  await row.getByRole('button', { name: 'Add chat' }).click();
  const search = page
    .getByTestId('session-picker')
    .getByPlaceholder('Search by ID or name…');
  await search.fill('person_503');
  await search.press('Enter');
  await row.getByLabel('Note (optional): person_503').fill('Muted');
  await save(page, bot);
  const stored = await api(request, 'GET', `${bots}/${bot}`);
  expect(stored.bot.message_policy.trigger['access-control']).toMatchObject({
    mode: 'blacklist',
    blacklist: ['person_503'],
  });
  // An empty synchronous response alone could also be a slow or broken
  // Runner. Correlate it with the exact policy decision for the inbound ID.
  const blocked = await send(request, bot, '503', 'blocked');
  expect(blocked.status()).toBe(200);
  const result = await blocked.json();
  expect(result).toMatchObject({
    code: 0,
    data: { session_id: '503', message: [] },
  });
  const event = `platform:${bot}:${result.data.reply_to}`;
  const trace = await api(
    request,
    'GET',
    `/api/v1/monitoring/executions/event/${event}`,
  );
  expect(trace.row).toMatchObject({
    event_id: event,
    bot_id: bot,
    status: 'ignored',
    handling: 'policy',
    policy_item: 'access-control',
  });
  expect(await reply(request, bot, '504', 'active')).toEqual(
    'e2e echo: active',
  );
  await page.reload();
  await tab.click();
  await row.getByRole('button').first().click();
  await row.getByRole('button', { name: 'Remove person_503' }).click();
  await save(page, bot);
  expect(await reply(request, bot, '503', 'restored')).toEqual(
    'e2e echo: restored',
  );
});

test('switch between two concurrent private sessions without leaking the other reply', async ({
  page,
  request,
}) => {
  const bot = await createBot(request, 'Parallel support');
  const sessions = ['505', '506'];
  const results = await Promise.all(
    sessions.map((id) => reply(request, bot, id, `Ticket ${id}`)),
  );
  expect(results).toEqual(['e2e echo: Ticket 505', 'e2e echo: Ticket 506']);
  await expectTurns(request, bot, sessions);
  await openApp(page, `/home/bots?id=${bot}&tab=sessions`);
  const panel = page.getByRole('tabpanel', { name: 'Sessions' });
  for (const id of ['505', '506', '505']) {
    const other = id === '505' ? '506' : '505';
    await panel
      .getByRole('button', { name: new RegExp(`Contact ${id}`) })
      .click();
    await expect(
      panel.getByText(`e2e echo: Ticket ${id}`, { exact: true }),
    ).toBeVisible();
    await expect(
      panel.getByText(`e2e echo: Ticket ${other}`, { exact: true }),
    ).toHaveCount(0);
  }
});

test('accept a repeated HTTP event once and show one reply in the session monitor', async ({
  page,
  request,
}) => {
  const bot = await createBot(request, 'Duplicate support');
  const submit = () =>
    send(request, bot, '507', 'Repeated order', 'duplicate-507');
  const responses = await Promise.all([submit(), submit()]);
  expect(responses.map((r) => r.status()).sort()).toEqual([200, 409]);
  const duplicate = await responses.find((r) => r.status() === 409)!.json();
  expect(duplicate.code).toBe(40901);
  expect(duplicate.msg).toContain('idempotency');
  const accepted = (await responses.find((r) => r.status() === 200)!.json())
    .data;
  expect(accepted.message).toMatchObject([
    { type: 'Plain', text: 'e2e echo: Repeated order' },
  ]);
  expect(await reply(request, bot, '507', 'Next order')).toEqual(
    'e2e echo: Next order',
  );
  await expectTurns(request, bot, ['507', '507']);
  await openApp(page, `/home/bots?id=${bot}&tab=sessions`);
  const panel = page.getByRole('tabpanel', { name: 'Sessions' });
  await panel.getByRole('button', { name: /Contact 507/ }).click();
  await expect(
    panel.getByText('e2e echo: Next order', { exact: true }),
  ).toBeVisible();
  await expect(
    panel.getByText('e2e echo: Repeated order', { exact: true }),
  ).toHaveCount(1);
});

test('grant and revoke a bot administrator while another user stays unprivileged', async ({
  page,
  request,
}) => {
  const bot = await createBot(request, 'Operator check');
  await api(request, 'PUT', '/api/v1/workspaces/current/language', {
    language: 'en_US',
  });
  await api(request, 'PUT', `${bots}/${bot}`, {
    command_settings: { denied_reply: 'notice' },
  });
  const status = (session: string) => reply(request, bot, session, '/status');
  expect(await status('508')).toEqual('Permission denied');
  await openApp(page, `/home/bots?id=${bot}&tab=sessions`);
  await page.getByRole('button', { name: /Manage Admins/ }).click();
  const dialog = page.getByRole('dialog', { name: 'Admins' });
  await dialog.getByRole('button', { name: 'Add Admin' }).click();
  const picker = page.getByTestId('session-picker');
  const input = picker.getByPlaceholder('Search users by ID or name…');
  await input.fill('group_508');
  await expect(picker.getByRole('alert')).toHaveText(
    'Only private chats can be chosen here.',
  );
  await input.fill('508');
  await input.press('Enter');
  const row = dialog.getByRole('row').filter({ hasText: '508' });
  await expect(row).toBeVisible();
  expect(await status('508')).toEqual(
    expect.stringContaining('Bot: Operator check'),
  );
  expect(await status('509')).toEqual('Permission denied');
  await row.getByRole('button').click();
  await expect(row).toHaveCount(0);
  expect(await status('508')).toEqual('Permission denied');
});
