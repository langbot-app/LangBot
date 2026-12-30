import { bots, createBot, reply, send } from './http-bot';
import {
  type APIRequestContext,
  expect,
  type Page,
  recordExpectedLogs,
  test,
} from './observed';
import { api, openApp, pipelineId, restartCore } from './stack';

test.beforeEach(async ({ page }) => {
  page.setDefaultTimeout(12_000);
  await page.addInitScript(() => {
    localStorage.setItem('langbot_bot_detail_guide_v1', 'completed');
  });
});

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

const languagePath = '/api/v1/workspaces/current/language';

async function noticeBot(request: APIRequestContext, name: string) {
  const bot = await createBot(request, name);
  await api(request, 'PUT', `${bots}/${bot}`, {
    command_settings: { denied_reply: 'notice' },
  });
  return bot;
}

test('workspace language changes live bot notices while the dashboard stays in English', async ({
  page,
  request,
}) => {
  const bot = await noticeBot(request, 'Language desk');
  const status = () => reply(request, bot, '510', '/status');
  await api(request, 'PUT', languagePath, { language: 'en_US' });
  expect(await status()).toBe('Permission denied');
  const settings = '/home?action=showWorkspaceSettings';
  await openApp(page, settings);
  const picker = page.getByRole('combobox', {
    name: 'Workspace language',
    exact: true,
  });
  await expect(picker).toHaveText('English');
  try {
    for (const [label, language, notice] of [
      ['日本語', 'ja_JP', 'この操作の権限がありません'],
      ['English', 'en_US', 'Permission denied'],
    ]) {
      await picker.click();
      const saved = page.waitForResponse(
        (r) => r.request().method() === 'PUT' && r.url().endsWith(languagePath),
      );
      await page.getByRole('option', { name: label, exact: true }).click();
      expect((await (await saved).json()).code).toBe(0);
      await expect(picker).toHaveText(label);
      expect((await api(request, 'GET', languagePath)).language).toBe(language);
      expect(await status()).toBe(notice);
      await page.goto(settings);
      await expect(picker).toHaveText(label);
    }
  } finally {
    if ((await api(request, 'GET', languagePath)).language !== 'en_US') {
      await api(request, 'PUT', languagePath, { language: 'en_US' });
    }
  }
});

test('change status access on one bot without granting it to another bot', async ({
  page,
  request,
}) => {
  await api(request, 'PUT', languagePath, { language: 'en_US' });
  const bot = await noticeBot(request, 'Dispatch desk');
  const other = await noticeBot(request, 'Returns desk');
  const status = (id: string) => reply(request, id, '511', '/status');
  expect(await status(bot)).toBe('Permission denied');
  expect(await status(other)).toBe('Permission denied');
  await openApp(page, `/home/bots?id=${bot}`);
  for (const [label, permission] of [
    ['Everyone', 'everyone'],
    ['Admins only', 'admins'],
  ]) {
    await page.getByRole('tab', { name: 'Plugins & commands' }).click();
    await page.getByTestId('system-commands-button').click();
    const sheet = page.getByTestId('system-commands-sheet');
    const access = sheet.getByRole('combobox', { name: 'Who may use /status' });
    await expect(access).toHaveText(
      permission === 'everyone' ? 'Admins only' : 'Everyone',
    );
    await access.click();
    await page.getByRole('option', { name: label, exact: true }).click();
    await sheet.getByRole('button', { name: 'Close' }).click();
    await save(page, bot);
    const saved = (await api(request, 'GET', `${bots}/${bot}`)).bot;
    expect(saved.command_settings.builtin.status).toMatchObject({
      enabled: true,
      permission,
    });
    if (permission === 'everyone') {
      expect(await status(bot)).toContain('Bot: Dispatch desk');
      await page.reload();
    } else {
      expect(await status(bot)).toBe('Permission denied');
    }
    expect(await status(other)).toBe('Permission denied');
  }
});

test('open a monitored execution and isolate its conversation from the same user on another bot', async ({
  page,
  request,
}) => {
  const bot = await createBot(request, 'Tracking desk');
  const other = await createBot(request, 'Billing desk');
  const session = '512';
  const previous = 'Collect shipment CX401';
  const foreign = 'Invoice details BZ631';
  const current = 'Confirm delivery EZ219';
  for (const [id, text] of [
    [bot, previous],
    [other, foreign],
    [bot, current],
  ]) {
    expect(await reply(request, id, session, text)).toBe('e2e echo: ' + text);
  }
  await expectTurns(request, bot, [session, session]);
  await expectTurns(request, other, [session]);
  const { messages } = await api(
    request,
    'GET',
    '/api/v1/monitoring/messages?botId=' + bot,
  );
  const messageIds = (rows: { id: string }[]) => rows.map((r) => r.id).sort();
  await openApp(page, '/home/monitoring');
  const detail = (section: string) =>
    page.waitForResponse((r) => {
      const url = new URL(r.url());
      return (
        url.pathname.startsWith('/api/v1/monitoring/executions/pipeline/') &&
        url.searchParams.get('section') === section
      );
    });
  const row = page.getByRole('button').filter({ hasText: current });
  await expect(row).toContainText('Tracking desk');
  const overview = detail('overview');
  await row.click();
  const { data } = await (await overview).json();
  expect(data.row).toMatchObject({
    bot_id: bot,
    session_id: 'person_' + session,
    status: 'success',
  });
  const sheet = page.getByRole('dialog');
  await expect(sheet).toContainText('e2e echo: ' + current);
  await expect(sheet).not.toContainText(previous);
  const history = detail('conversation');
  await sheet.getByRole('tab', { name: /^Conversation context/ }).click();
  const result = (await (await history).json()).data;
  expect(result.row.id).toBe(data.row.id);
  expect(messageIds(result.pages.conversation.items)).toEqual(
    messageIds(messages),
  );
  const panel = sheet.getByRole('tabpanel');
  await expect(panel).toContainText('e2e echo: ' + previous);
  await expect(panel).toContainText('e2e echo: ' + current);
  await expect(panel).not.toContainText(foreign);
});

async function selectContact(page: Page, bot: string, session: string) {
  await openApp(page, '/home/bots?id=' + bot + '&tab=sessions');
  const panel = page.getByRole('tabpanel', { name: 'Sessions' });
  await panel
    .getByRole('button', { name: new RegExp('Contact ' + session) })
    .click();
  return panel;
}

test('cancel then reset one live conversation without clearing its history or its neighbor', async ({
  page,
  request,
}) => {
  const bot = await createBot(
    request,
    'Conversation desk',
    process.env.LANGBOT_BOT_HISTORY!,
  );
  const turn = async (session: string, marker: string, previous?: string) => {
    const text =
      'LB_GROUP=' +
      session +
      ' LB_TURN=' +
      (previous ? 2 : 1) +
      ' LB_TOKEN=' +
      marker +
      ' LB_PREVIOUS=' +
      (previous ?? 'none');
    expect(await reply(request, bot, session, text)).toBe(
      'Received GROUP_ACK=' + marker,
    );
  };
  await turn('519', 'da01');
  await turn('520', 'db01');
  await expectTurns(request, bot, ['519', '520']);
  const panel = await selectContact(page, bot, '519');
  const reset = panel.getByRole('button', { name: 'Reset context' });
  const dialog = page.getByRole('dialog', { name: 'Reset context' });
  const resets: unknown[] = [];
  page.on('request', (r) => {
    if (
      new URL(r.url()).pathname === '/api/v1/monitoring/sessions/reset-context'
    )
      resets.push(r.postDataJSON());
  });
  await reset.click();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await turn('519', 'da02', 'da01');
  await expectTurns(request, bot, ['519', '520', '519']);
  expect(resets).toEqual([]);
  await reset.click();
  await dialog.getByRole('button', { name: 'Reset context' }).click();
  await expect(
    page.getByText(
      'Context reset. New messages will start a fresh conversation.',
    ),
  ).toBeVisible();
  expect(resets).toEqual([{ bot_id: bot, session_id: 'person_519' }]);
  await turn('519', 'da03');
  await turn('520', 'db02', 'db01');
  await expectTurns(request, bot, ['519', '520', '519', '519', '520']);
  await selectContact(page, bot, '519');
  for (const marker of ['da01', 'da02', 'da03'])
    await expect(
      panel.getByText('Received GROUP_ACK=' + marker, { exact: true }),
    ).toBeVisible();
  await expect(panel).not.toContainText('db02');
});

async function pushLinks(page: Page, bot: string, session: string) {
  const panel = await selectContact(page, bot, session);
  await panel.getByRole('button', { name: /^Push links/ }).click();
  return page.getByRole('dialog', { name: 'Push links' });
}

async function addPushLink(page: Page, name: string, keywords = '') {
  const dialog = page.getByRole('dialog', { name: 'Push links' });
  await dialog.getByRole('button', { name: 'New push link' }).click();
  await dialog.locator('#push-hook-name').fill(name);
  await dialog.locator('#push-hook-keywords').fill(keywords);
  await dialog.getByRole('button', { name: 'Create', exact: true }).click();
  const row = dialog.getByTestId('session-push-hook').filter({ hasText: name });
  await expect(row).toBeVisible();
  return row;
}

async function savedLinks(request: APIRequestContext, bot: string) {
  const { items } = await api(
    request,
    'GET',
    bots + '/' + bot + '/push-webhooks',
  );
  // Keep link URLs and signing material out of assertion output.
  return items.map(
    ({
      name,
      session_id,
      target_id,
      keywords,
      enabled,
    }: {
      name: string;
      session_id: string;
      target_id: string;
      keywords: string[];
      enabled: boolean;
    }) => ({ name, session_id, target_id, keywords, enabled }),
  );
}

test('send a test push to the selected contact and disable further sends after reload', async ({
  page,
  request,
}) => {
  const bot = await createBot(
    request,
    'Shift notifications',
    pipelineId,
    process.env.LANGBOT_PUSH_RECEIVER!,
  );
  for (const session of ['521', '522'])
    await reply(request, bot, session, 'Join shift');
  await expectTurns(request, bot, ['521', '522']);
  await pushLinks(page, bot, '521');
  const link = await addPushLink(page, 'Shift change');
  await link.getByRole('button', { name: 'Send test' }).click();
  await expect(
    page.getByText('Test message sent', { exact: true }),
  ).toBeVisible({ timeout: 20_000 });
  const enabled = link.getByRole('switch', { name: 'Enabled' });
  await enabled.click();
  await expect(enabled).not.toBeChecked();
  await pushLinks(page, bot, '521');
  await expect(link.getByRole('button', { name: 'Send test' })).toBeDisabled();
  expect(await savedLinks(request, bot)).toEqual([
    {
      name: 'Shift change',
      session_id: 'person_521',
      target_id: '521',
      enabled: false,
      keywords: [],
    },
  ]);
  const other = await pushLinks(page, bot, '522');
  await expect(
    other.getByText('This conversation has no push links yet.'),
  ).toBeVisible();
  await expect(other.getByTestId('session-push-hook')).toHaveCount(0);
});

test('edit a push link and persist only distinct nonempty keywords', async ({
  page,
  request,
}) => {
  const bot = await createBot(request, 'Dispatch alerts');
  await reply(request, bot, '523', 'Start dispatch');
  await expectTurns(request, bot, ['523']);
  await pushLinks(page, bot, '523');
  const row = await addPushLink(page, 'Fulfillment', 'old');
  await row.getByRole('button', { name: 'Edit', exact: true }).click();
  await page.locator('#push-hook-name').fill('Overnight');
  await page
    .locator('#push-hook-keywords')
    .fill(' urgent,  ，urgent，packing, ');
  await page
    .getByRole('dialog', { name: 'Push links' })
    .getByRole('button', { name: 'Save', exact: true })
    .click();
  await expect(page.getByTestId('session-push-hook')).toContainText(
    'Overnight',
  );
  expect(await savedLinks(request, bot)).toEqual([
    {
      name: 'Overnight',
      session_id: 'person_523',
      target_id: '523',
      keywords: ['urgent', 'packing'],
      enabled: true,
    },
  ]);
  const reopened = await pushLinks(page, bot, '523');
  await reopened.getByRole('button', { name: 'Edit', exact: true }).click();
  await expect(reopened.locator('#push-hook-keywords')).toHaveValue(
    'urgent, packing',
  );
});

test('cancel push link deletion before removing only the selected destination', async ({
  page,
  request,
}) => {
  const bot = await createBot(request, 'Room availability');
  await reply(request, bot, '524', 'Check availability');
  await expectTurns(request, bot, ['524']);
  await pushLinks(page, bot, '524');
  const old = await addPushLink(page, 'Old rooms');
  const keep = await addPushLink(page, 'New rooms');
  const before = await savedLinks(request, bot);
  expect(before).toHaveLength(2);
  const confirm = page.getByRole('alertdialog', {
    name: 'Delete this push link?',
  });
  const remove = old.getByRole('button', { name: 'Delete' });
  await remove.click();
  await expect(confirm).toContainText('Old rooms');
  await confirm.getByRole('button', { name: 'Cancel' }).click();
  await expect(confirm).toHaveCount(0);
  expect(await savedLinks(request, bot)).toEqual(before);
  await remove.click();
  await confirm.getByRole('button', { name: 'Delete' }).click();
  await expect(old).toHaveCount(0);
  await expect(keep).toBeVisible();
  expect(await savedLinks(request, bot)).toEqual([
    {
      name: 'New rooms',
      session_id: 'person_524',
      target_id: '524',
      keywords: [],
      enabled: true,
    },
  ]);
});

test('restore the built-in reply card without saving a copy of its HTML', async ({
  page,
  request,
}) => {
  const bot = await createBot(request, 'Reply cards');
  const conversion = async () =>
    (await api(request, 'GET', bots + '/' + bot)).bot.message_policy.output[
      'message-conversion'
    ];
  const row = page.locator('[data-policy-setting="long-text"]');
  const expand = async () => {
    await page.getByRole('tab', { name: 'Message policy' }).click();
    await row.getByRole('button').first().click();
  };
  await openApp(page, '/home/bots?id=' + bot);
  await expand();
  const [templates] = await Promise.all([
    page.waitForResponse((r) =>
      r.url().endsWith('/workspaces/current/services/render/templates'),
    ),
    row.getByText('HTML template', { exact: true }).click(),
  ]);
  const { card, html } = (await templates.json()).data;
  expect(card).toContain('{{ content_html }}');
  expect(card).not.toBe(html);
  const editor = row.getByRole('textbox', { name: 'Template', exact: true });
  await expect(editor).toHaveValue(card);
  const custom = '<main>Order notice: {{ content }}</main>';
  await editor.fill(custom);
  await save(page, bot);
  expect(await conversion()).toMatchObject({
    strategy: 'html',
    template: custom,
  });
  await page.reload();
  await expand();
  await expect(editor).toHaveValue(custom);
  await row.getByRole('button', { name: 'Restore built-in template' }).click();
  await expect(editor).toHaveValue(card);
  await save(page, bot);
  expect(await conversion()).toMatchObject({ strategy: 'html', template: '' });
  await page.reload();
  await expand();
  await expect(editor).toHaveValue(card);
  await expect(row.getByText('Built-in', { exact: true })).toBeVisible();
});

test('a failed bot execution opens alert settings without subscribing or sending a notification', async ({
  page,
  request,
}) => {
  const alerts = '/api/v1/alerts';
  const original = (await api(request, 'GET', alerts + '/settings')).settings;
  expect(original.enabled).toBe(false);
  const bot = await createBot(request, 'Failure monitoring');
  const start = new Date();
  const failed = await send(request, bot, '525', 'error-policy-probe');
  expect(failed.status()).toBe(200);
  expect((await failed.json()).code).toBe(0);
  const runs = '/api/v1/monitoring/executions?botId=' + bot;
  await expect
    .poll(
      async () => (await api(request, 'GET', runs)).summary.executions.failed,
    )
    .toBeGreaterThan(0);
  const end = new Date();
  const [summary] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(alerts + '/summary')),
    openApp(page, '/home/monitoring?botId=' + bot),
  ]);
  expect(await summary.json()).toMatchObject({
    code: 0,
    data: { enabled_instance_wide: true, enabled: false },
  });
  await page.getByRole('button', { name: 'Enable alerts' }).click();
  await expect(page.locator('#alerts-enabled')).toBeVisible();
  await expect(page.locator('#alerts-enabled')).not.toBeChecked();
  await page.keyboard.press('Escape');
  await expect(page.locator('#alerts-enabled')).toHaveCount(0);
  await expect(page).toHaveURL('/home/monitoring?botId=' + bot);
  expect((await api(request, 'GET', alerts + '/settings')).settings).toEqual(
    original,
  );
  expect(
    (await api(request, 'GET', alerts + '/deliveries')).deliveries,
  ).toEqual([]);
  const probe =
    'Agent runner plugin:e#e/agent-runner-qa/default execution failed: QA runner failure at http://internal.invalid/api token=<redacted> Traceback (most recent call last): QA diagnostic';
  recordExpectedLogs(
    start,
    end,
    'The QA runner deliberately fails one turn to expose the alerts entry.',
    [
      'core|CORE.PIPELINE|_check_output||' + probe,
      'core|CORE.PIPELINE|handle||Conversation(#) Request Failed: Traceback *langbot.pkg.agent.runner.errors.RunnerExecutionError: ' +
        probe,
    ],
  );
});
