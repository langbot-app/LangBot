import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  type SessionCandidateMock,
} from './fixtures/langbot-api';

const hourAgo = () => new Date(Date.now() - 3_600_000).toISOString();

function candidate(
  bot: 'bot-a' | 'bot-b',
  session: string,
  name: string | null,
  sender: string | null = null,
): SessionCandidateMock {
  const [type, id] = session.split('_') as ['person' | 'group', string];
  return {
    bot_uuid: bot,
    bot_name: bot === 'bot-a' ? 'Support bot' : 'Ops bot',
    platform: null,
    session,
    type,
    id,
    display_name: name,
    last_sender_name: sender,
    last_active: hourAgo(),
    message_count: 2,
  };
}

const candidates = [
  candidate('bot-a', 'person_42', 'Alice'),
  candidate('bot-a', 'group_123', null, 'Cam'),
  candidate('bot-b', 'person_77', 'Bob'),
  candidate('bot-b', 'group_900', null, 'Dee'),
];

async function openForm(page: Page) {
  const requests: URL[] = [];
  await installLangBotApiMocks(page, {
    authenticated: true,
    sessionCandidates: candidates,
  });
  page.on('request', (request) => {
    if (request.url().includes('/monitoring/session-candidates'))
      requests.push(new URL(request.url()));
  });
  await page.route('**/api/v1/platform/bots', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          bots: [
            { uuid: 'bot-a', name: 'Support bot', adapter: 'x' },
            { uuid: 'bot-b', name: 'Ops bot', adapter: 'x' },
          ],
        },
      },
    }),
  );
  await page.goto('/tests/e2e/fixtures/session-form.html');
  return requests;
}

const saved = async (page: Page) =>
  JSON.parse((await page.getByTestId('saved-values').textContent()) || '{}');

test('session-selector lists every bot grouped until bot_field is set', async ({
  page,
}) => {
  const requests = await openForm(page);
  const notify = page.getByRole('combobox', { name: 'Notify chat' });
  // A stored value that is not a recent chat still shows.
  await expect(notify).toContainText('person_legacy');
  await notify.click();
  const picker = page.getByTestId('session-picker');
  await expect(picker.getByText('Support bot', { exact: true })).toBeVisible();
  await expect(picker.getByText('Ops bot', { exact: true })).toBeVisible();
  await expect(picker.getByRole('option')).toHaveCount(4);
  await expect(picker.getByRole('option', { name: /Group 900/ })).toContainText(
    'last: Dee',
  );
  await picker.getByPlaceholder('Search by ID or name…').fill('bob');
  await picker.getByRole('option', { name: /Bob/ }).click();
  await expect(notify).toContainText('Bob');
  await expect(notify).toContainText('Ops bot');
  await expect.poll(async () => (await saved(page)).notify).toBe('person_77');

  // Binding the bot narrows the candidates to that bot.
  await page.getByRole('combobox').first().click();
  await page.getByRole('option', { name: 'Support bot' }).click();
  await notify.click();
  await expect(picker.getByRole('option')).toHaveCount(2);
  await expect(picker.getByText('Bob')).toHaveCount(0);
  await expect
    .poll(() =>
      requests.some((url) => url.searchParams.get('botId') === 'bot-a'),
    )
    .toBe(true);
  await page.screenshot({
    path: 'test-results/session-selector-form.png',
    fullPage: true,
  });
  await picker.getByRole('option', { name: /Alice/ }).click();
  await expect.poll(async () => (await saved(page)).notify).toBe('person_42');
});

test('session-multi-selector honours session_types and allow_wildcard', async ({
  page,
}) => {
  await openForm(page);
  const field = page
    .locator('[data-slot="form-item"]')
    .filter({ hasText: 'Watched groups' });
  await field.getByRole('button', { name: 'Add chat' }).click();
  const picker = page.getByTestId('session-picker');
  const search = picker.getByPlaceholder('Search by ID or name…');
  // session_types: [group] hides private chats and the person wildcard.
  await expect(picker.getByText('Alice')).toHaveCount(0);
  await expect(picker.getByRole('option', { name: /All private/ })).toHaveCount(
    0,
  );
  await picker.getByRole('option', { name: /Group 123/ }).click();
  await field.getByRole('button', { name: 'Add chat' }).click();
  await search.fill('person_5');
  await expect(picker.getByRole('alert')).toHaveText(
    'Only groups can be chosen here.',
  );
  await search.fill('group_*');
  await search.press('Enter');
  await field.getByRole('button', { name: 'Add chat' }).click();
  await search.fill('group_555');
  await search.press('Enter');
  await expect(field.getByTestId('session-list')).toContainText('All groups');
  await expect
    .poll(async () => (await saved(page)).watch)
    .toEqual(['group_123', 'group_*', 'group_555']);
  await field.getByRole('button', { name: 'Remove group_*' }).click();
  await expect
    .poll(async () => (await saved(page)).watch)
    .toEqual(['group_123', 'group_555']);
});
