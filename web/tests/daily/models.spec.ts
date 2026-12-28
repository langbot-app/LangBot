import { expect, test, type Page } from '@playwright/test';
import { api, openApp, restartCore } from './stack';

const dialog = process.env.LANGBOT_DIALOG_PIPELINE!;
const retry = process.env.LANGBOT_RETRY_PIPELINE!;
const reply = (page: Page, token: string, result = 'Accepted') =>
  page.getByText(`${result} GROUP_ACK=${token}`, { exact: true });

// The model checks the previous user turn and assistant acknowledgement in
// the actual prompt. A first turn rejects old or foreign conversation markers.
async function turn(
  page: Page,
  group: string,
  token: string,
  previous?: string,
) {
  const input = page.getByPlaceholder('Send Private Chat message...');
  await expect(input).toBeEnabled({ timeout: 25_000 });
  await input.fill(
    `LB_GROUP=${group} LB_TURN=${previous ? 2 : 1} LB_TOKEN=${token} LB_PREVIOUS=${previous ?? 'none'}`,
  );
  await input.press('Enter');
  await expect(
    reply(page, token, group === 'retry' ? 'Recovered' : 'Accepted'),
  ).toBeVisible({ timeout: 25_000 });
}

test('continue a LocalAgent conversation after reloading the browser', async ({
  page,
}) => {
  await openApp(page, `/home/pipelines?id=${dialog}`);
  await turn(page, 'reload', 'aa01');
  await page.reload();
  await expect(reply(page, 'aa01')).toBeVisible();
  await turn(page, 'reload', 'aa02', 'aa01');
  await expect(page.locator('.user-message-bubble')).toHaveCount(2);
});

test('two tabs on one pipeline keep separate model histories and replies', async ({
  page,
  context,
}) => {
  const other = await context.newPage();
  await Promise.all(
    [page, other].map((tab) => openApp(tab, `/home/pipelines?id=${dialog}`)),
  );
  await Promise.all([turn(page, 'east', 'bb01'), turn(other, 'west', 'cc01')]);
  await Promise.all([
    turn(page, 'east', 'bb02', 'bb01'),
    turn(other, 'west', 'cc02', 'cc01'),
  ]);
  await expect(page.getByText(/GROUP_ACK=cc/)).toHaveCount(0);
  await expect(other.getByText(/GROUP_ACK=bb/)).toHaveCount(0);
});

test('a retried model request produces one reply and one history entry', async ({
  page,
}) => {
  await openApp(page, `/home/pipelines?id=${retry}`);
  await turn(page, 'retry', 'dd01');
  const history = page.waitForResponse(
    (r) =>
      new URL(r.url()).pathname ===
      `/api/v1/pipelines/${retry}/ws/messages/person`,
  );
  await page.reload();
  expect((await (await history).json()).data.messages).toMatchObject([
    { role: 'user' },
    { role: 'assistant', is_final: true },
  ]);
  await expect(reply(page, 'dd01', 'Recovered')).toBeVisible();
});

test('LocalAgent resumes a conversation after Core restarts', async ({
  page,
}) => {
  await openApp(page, `/home/pipelines?id=${dialog}`);
  await turn(page, 'restart', 'ee01');
  await restartCore();
  await turn(page, 'restart', 'ee02', 'ee01');
});

test('reset a debug conversation and start with empty model history', async ({
  page,
  context,
}) => {
  const ws = `/api/v1/pipelines/${dialog}/ws`;
  const connected = page.waitForEvent(
    'websocket',
    (socket) => new URL(socket.url()).pathname === ws + '/connect',
  );
  await openApp(page, `/home/pipelines?id=${dialog}`);
  const session = new URL((await connected).url()).searchParams.get(
    'session_id',
  );
  expect(session).toBeTruthy();
  const history = async () =>
    (
      await api(
        page.request,
        'GET',
        ws + '/messages/person?session_id=' + session,
      )
    ).messages;
  await turn(page, 'reset', 'ff01');
  await expect
    .poll(history)
    .toMatchObject([{ role: 'user' }, { role: 'assistant', is_final: true }]);
  const neighbor = await context.newPage();
  await openApp(neighbor, `/home/pipelines?id=${dialog}`);
  await turn(neighbor, 'neighbor', 'ab01');
  const reset = page.waitForResponse((r) => {
    const url = new URL(r.url());
    return (
      r.request().method() === 'POST' &&
      url.pathname === ws + '/reset/person' &&
      url.searchParams.get('session_id') === session
    );
  });
  await page
    .getByRole('button', { name: 'Reset Conversation', exact: true })
    .click();
  expect((await (await reset).json()).code).toBe(0);
  expect(await history()).toEqual([]);
  await expect(reply(page, 'ff01')).toHaveCount(0);
  await turn(page, 'reset', 'ff02');
  await turn(neighbor, 'neighbor', 'ab02', 'ab01');
  await page.reload();
  await expect(reply(page, 'ff02')).toBeVisible();
  await expect(reply(page, 'ff01')).toHaveCount(0);
});
