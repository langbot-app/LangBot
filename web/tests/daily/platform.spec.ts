import { expect, test, type Page } from './observed';
import { api, openApp, restartCore } from './stack';
import { bots, createBot, reply } from './http-bot';

const upgraded = process.env.LANGBOT_UPGRADE_BOT!;
const account = process.env.LANGBOT_MENU_BOT!;
const checks = bots + '/_/upgrade-checks';

type Item = {
  id: string;
  code: string;
  confirmed: boolean;
  params: { bot_uuid?: string };
};
const review = async (page: Page) => {
  await openApp(page, '/home/bots');
  await page
    .getByTestId('upgrade-checks-banner')
    .getByRole('button', { name: 'Review' })
    .click();
  return page.getByRole('dialog', { name: 'Upgrade check' });
};
async function items(page: Page): Promise<Item[]> {
  return (await api(page.request, 'GET', checks)).items;
}

test('acknowledge just the Chat settings notice and leave other upgrade items open', async ({
  page,
}) => {
  const all = await items(page);
  const target = all.find(
    (item) =>
      item.code === 'chat_settings_moved' && item.params.bot_uuid === upgraded,
  );
  expect(target).toBeDefined();
  expect(all.filter((item) => item.confirmed)).toEqual([]);
  const sheet = await review(page);
  const notice = sheet.getByTestId('upgrade-check-chat_settings_moved');
  await expect(notice).toContainText('Inherited desk');
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(checks + '/confirm')),
    notice.getByRole('button', { name: 'Got it' }).click(),
  ]);
  expect(response.request().postDataJSON()).toEqual({ id: target!.id });
  expect((await response.json()).code).toBe(0);
  await expect(notice).toHaveCount(0);
  await expect(
    sheet.getByTestId('upgrade-check-command_prefix_changed'),
  ).toBeVisible();
  expect(
    (await items(page)).filter((item) => item.confirmed).map((item) => item.id),
  ).toEqual([target!.id]);
});

test('restore both legacy command prefixes only on the affected bot', async ({
  page,
}) => {
  const sheet = await review(page);
  const notice = sheet.getByTestId('upgrade-check-command_prefix_changed');
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(checks + '/action')),
    notice.getByRole('button', { name: 'Also accept ! and ！' }).click(),
  ]);
  expect(response.request().postDataJSON()).toEqual({
    id: 'command_prefix_changed:' + upgraded,
    action: 'restore_prefixes',
  });
  expect((await response.json()).code).toBe(0);
  await expect(notice).toHaveCount(0);
  const read = async (id: string) =>
    (await api(page.request, 'GET', bots + '/' + id)).bot.command_settings
      .prefixes;
  expect(await read(upgraded)).toEqual(['/', '!', '！']);
  expect(await read(account)).toEqual(['/']);
  const current = await items(page);
  expect(current.some((item) => item.code === 'command_prefix_changed')).toBe(
    false,
  );
  expect(
    current.some(
      (item) => item.code === 'chat_settings_moved' && item.confirmed,
    ),
  ).toBe(true);
});

test('acknowledge the remaining upgrade checks and keep them acknowledged across restart', async ({
  page,
}) => {
  const sheet = await review(page);
  const before = await items(page);
  expect(before.some((item) => !item.confirmed)).toBe(true);
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(checks + '/confirm-all')),
    sheet.getByRole('button', { name: 'Acknowledge all' }).click(),
  ]);
  expect((await response.json()).code).toBe(0);
  await expect(sheet).toHaveCount(0);
  await expect(page.getByTestId('upgrade-checks-banner')).toHaveCount(0);
  await page.goto('about:blank');
  await restartCore();
  const [reloaded] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(checks)),
    page.goto('/home/bots'),
  ]);
  const rows: Item[] = (await reloaded.json()).data.items;
  expect(rows.map((item) => item.id).sort()).toEqual(
    before.map((item) => item.id).sort(),
  );
  expect(rows.every((item) => item.confirmed)).toBe(true);
  await expect(page.getByTestId('upgrade-checks-banner')).toHaveCount(0);
});

test('refresh the Official Account menu twice against the local read-only peer', async ({
  page,
}) => {
  const endpoint = bots + '/' + account + '/platform-api';
  const read = () =>
    page.waitForResponse(
      (r) => r.request().method() === 'POST' && r.url().endsWith(endpoint),
    );
  const actions: string[] = [];
  page.on('request', (r) => {
    if (r.url().endsWith(endpoint)) actions.push(r.postDataJSON().action);
  });
  const [first] = await Promise.all([
    read(),
    openApp(page, '/home/bots?id=' + account + '&tab=menu'),
  ]);
  expect(first.request().postDataJSON()).toEqual({
    action: 'menu.get',
    params: {},
  });
  expect(await first.json()).toMatchObject({
    code: 0,
    data: { saved: { buttons: [] }, published: null },
  });
  const panel = page.getByTestId('wxoa-menu-editor');
  await expect(
    panel.getByText('Not synced to WeChat', { exact: true }),
  ).toBeVisible();
  await panel.getByRole('button', { name: 'More actions' }).click();
  const [again] = await Promise.all([
    read(),
    page.getByRole('menuitem', { name: 'Refresh sync status' }).click(),
  ]);
  expect(await again.json()).toMatchObject({
    code: 0,
    data: { published: null },
  });
  await expect(panel.getByTestId('wxoa-menu-save')).toBeDisabled();
  expect(actions.length).toBeGreaterThanOrEqual(2);
  expect(actions.every((name) => name === 'menu.get')).toBe(true);
});

test('cancel then reset a single conversation push link without changing either subscription', async ({
  page,
  request,
}) => {
  const bot = await createBot(request, 'Notification desk');
  expect(await reply(request, bot, '581', 'Join')).toBe('e2e echo: Join');
  await openApp(page, '/home/bots?id=' + bot + '&tab=sessions');
  const panel = page.getByRole('tabpanel', { name: 'Sessions' });
  await panel.getByRole('button', { name: /Contact 581/ }).click();
  await panel.getByRole('button', { name: /^Push links/ }).click();
  const dialog = page.getByRole('dialog', { name: 'Push links' });
  const row = (name: string) =>
    dialog.getByTestId('session-push-hook').filter({ hasText: name });
  for (const name of ['North depot', 'South depot']) {
    await dialog.getByRole('button', { name: 'New push link' }).click();
    await dialog.locator('#push-hook-name').fill(name);
    await dialog.getByRole('button', { name: 'Create', exact: true }).click();
    await expect(row(name)).toBeVisible();
  }
  const path = bots + '/' + bot + '/push-webhooks';
  type Link = {
    uuid: string;
    name: string;
    url: string;
    session_id: string;
    enabled: boolean;
  };
  const read = async () => {
    const links: Link[] = (await api(request, 'GET', path)).items;
    expect(links.length).toBe(2);
    return links.sort((a, b) => a.name.localeCompare(b.name));
  };
  const initial = await read();
  const button = row('North depot').getByRole('button', { name: 'Reset link' });
  const confirm = page.getByRole('alertdialog', {
    name: 'Reset this push link?',
  });
  await button.click();
  await confirm.getByRole('button', { name: 'Cancel' }).click();
  await expect(confirm).toHaveCount(0);
  const retained = await read();
  expect(
    retained.every((link, i) => !!link.url && link.url === initial[i].url),
  ).toBe(true);
  await button.click();
  const [response] = await Promise.all([
    page.waitForResponse((r) =>
      r.url().endsWith(path + '/' + initial[0].uuid + '/rotate'),
    ),
    confirm.getByRole('button', { name: 'Reset link' }).click(),
  ]);
  expect((await response.json()).code).toBe(0);
  await expect(page.getByText('Link reset', { exact: true })).toBeVisible();
  const after = await read();
  // Compare the generated destinations privately. Never put them in diagnostics.
  expect(Boolean(after[0].url) && after[0].url !== initial[0].url).toBe(true);
  expect(after[1].url === initial[1].url).toBe(true);
  const summary = (items: Link[]) =>
    items.map(({ uuid, name, session_id, enabled }) => ({
      uuid,
      name,
      session_id,
      enabled,
    }));
  expect(summary(after)).toEqual(summary(initial));
});
