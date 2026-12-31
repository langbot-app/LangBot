import { readFile } from 'node:fs/promises';
import { expect, test, type Page } from './observed';
import { api, openApp, restartCore } from './stack';

const conversations = '/api/v1/assistant/conversations';
const panel = (page: Page) =>
  page.getByRole('dialog', { name: 'Workspace assistant' });
const picker = (page: Page) =>
  panel(page).getByRole('combobox', { name: 'Select Model' });

async function openAssistant(page: Page, model = 'desk-main') {
  await openApp(page, '/home/bots');
  await page
    .getByRole('button', { name: 'Ask assistant', exact: true })
    .click();
  const models = picker(page);
  await expect(models).toBeVisible();
  if (!(await models.innerText()).includes(model)) {
    await models.click();
    await page.getByRole('option', { name: new RegExp(model) }).click();
  }
  await expect(models).toContainText(model);
  return panel(page);
}

async function send(
  page: Page,
  token: string,
  previous?: string,
  answer = 'Ready',
) {
  const chat = panel(page);
  const text =
    'LB_GROUP=' +
    token.slice(0, 2) +
    ' LB_TURN=' +
    (previous ? '2' : '1') +
    ' LB_TOKEN=' +
    token +
    ' LB_PREVIOUS=' +
    (previous ?? 'none');
  await chat.getByRole('textbox').fill(text);
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' && r.url().endsWith('/turn/stream'),
    ),
    chat.getByRole('button', { name: 'Send', exact: true }).click(),
  ]);
  expect(response.status()).toBe(200);
  expect(response.headers()['content-type']).toContain('application/x-ndjson');
  const path = new URL(response.url()).pathname.replace('/turn/stream', '');
  expect(path).toMatch(/^\/api\/v1\/assistant\/conversations\/[^/]+$/);
  await expect(
    chat.getByText(answer + ' GROUP_ACK=' + token, { exact: true }),
  ).toBeVisible({ timeout: 25000 });
  await expect(
    chat.getByRole('button', { name: 'Stop task', exact: true }),
  ).toHaveCount(0);
  return path;
}

test('resume an assistant conversation across Core restart and start an independent thread', async ({
  page,
}) => {
  const chat = await openAssistant(page);
  const path = await send(page, 'ac01');
  await page.goto('about:blank');
  await restartCore();
  await page.goto('/home/bots');
  await expect(chat).toContainText('Ready GROUP_ACK=ac01');
  expect(await send(page, 'ac02', 'ac01')).toBe(path);
  await chat
    .getByRole('button', { name: 'New conversation', exact: true })
    .click();
  await expect(chat).not.toContainText('Ready GROUP_ACK=ac02');
  const other = await send(page, 'ac03');
  expect(other).not.toBe(path);
  await chat
    .getByRole('combobox', { name: 'Conversations', exact: true })
    .click();
  await page.getByRole('option', { name: /LB_TOKEN=ac01/ }).click();
  await expect(chat).toContainText('Ready GROUP_ACK=ac02');
  await expect(chat).not.toContainText('Ready GROUP_ACK=ac03');
  const { conversations: rows } = await api(page.request, 'GET', conversations);
  expect(
    rows.map((row: { uuid: string }) => conversations + '/' + row.uuid).sort(),
  ).toEqual([path, other].sort());
});

test('send both assistant turns through the selected model after refreshing the page', async ({
  page,
}) => {
  await openAssistant(page, 'desk-alternate');
  const path = await send(page, 'ad01', undefined, 'Alternate');
  await page.reload();
  await expect(picker(page)).toContainText('desk-alternate');
  expect(await send(page, 'ad02', 'ad01', 'Alternate')).toBe(path);
  expect(await api(page.request, 'GET', path)).toMatchObject({
    model_uuid: process.env.LANGBOT_DESK_ALT,
    model_name: 'desk-alternate',
  });
});

test('change the approval mode on one conversation without rewriting its answer', async ({
  page,
}) => {
  const chat = await openAssistant(page);
  const path = await send(page, 'ae01');
  const before = await api(page.request, 'GET', path);
  const mode = chat.getByRole('button', { name: /Approval mode/ });
  await expect(mode).toHaveAttribute('data-mode', 'pre_approval');
  await mode.click();
  await page.getByRole('menuitemradio', { name: /Checkpoint/ }).click();
  await expect(mode).toHaveAttribute('data-mode', 'checkpoint');
  await page.reload();
  await expect(mode).toHaveAttribute('data-mode', 'checkpoint');
  expect(await api(page.request, 'GET', path)).toMatchObject({
    approval_mode: 'checkpoint',
    revision: before.revision + 1,
    messages: before.messages,
  });
});

test('include saved assistant feedback in a downloaded export and retract it after reload', async ({
  page,
}) => {
  const chat = await openAssistant(page);
  const path = await send(page, 'af01');
  const up = chat.getByRole('button', { name: 'Helpful', exact: true });
  const rate = async () => {
    const [response] = await Promise.all([
      page.waitForResponse((r) => r.url().endsWith(path + '/feedback')),
      up.click(),
    ]);
    expect((await response.json()).code).toBe(0);
    return response.request().postDataJSON().turn as string;
  };
  const turn = await rate();
  expect((await api(page.request, 'GET', path)).feedback[turn].rating).toBe(
    'up',
  );
  await page.goto('/home?action=showAssistantSettings');
  const [download] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: 'Export JSONL' }).click(),
  ]);
  const file = await readFile(await download.path(), 'utf-8');
  const rows = file
    .trim()
    .split('\n')
    .map((line) => JSON.parse(line))
    .filter((r) => r.uuid === turn);
  expect(rows).toHaveLength(1);
  expect(rows[0]).toMatchObject({
    feedback: 'up',
    conversation_uuid: path.split('/').at(-1),
    model_uuid: process.env.LANGBOT_DESK_MAIN,
  });
  await page.goto('/home/bots');
  await expect(up).toHaveAttribute('aria-pressed', 'true');
  expect(await rate()).toBe(turn);
  expect((await api(page.request, 'GET', path)).feedback[turn]).toBeUndefined();
});

test('keep an unsent follow-up out of assistant history when the panel is closed', async ({
  page,
}) => {
  const chat = await openAssistant(page);
  const path = await send(page, 'ba01');
  const saved = await api(page.request, 'GET', path);
  await chat.getByRole('textbox').fill('Check later');
  const toggle = page.getByRole('button', {
    name: 'Ask assistant',
    exact: true,
  });
  await toggle.click();
  await expect(chat).toBeHidden();
  await toggle.click();
  await expect(chat).toContainText('Ready GROUP_ACK=ba01');
  expect(await api(page.request, 'GET', path)).toMatchObject({
    messages: saved.messages,
    revision: saved.revision,
  });
});

test('explain why the assistant sandbox is unavailable without creating a session', async ({
  page,
}) => {
  const chat = await openAssistant(page);
  const path = '/api/v1/assistant/sandbox';
  const before = await api(page.request, 'GET', path);
  expect(before.state).toBe('disabled');
  const writes: string[] = [];
  page.on('request', (r) => {
    if (new URL(r.url()).pathname.startsWith(path) && r.method() !== 'GET')
      writes.push(r.method());
  });
  await chat.getByRole('button', { name: 'Assistant sandbox' }).click();
  const state = page.getByRole('dialog', { name: 'Assistant sandbox' });
  await expect(state.getByRole('status')).toHaveText('Not enabled');
  await expect(state).toContainText('box.enabled');
  await expect(state.getByRole('switch')).toHaveCount(0);
  expect(writes).toEqual([]);
  expect(await api(page.request, 'GET', path)).toEqual(before);
});
