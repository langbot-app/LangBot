import { createBot, reply } from './http-bot';
import { expect, type Page, test } from './observed';
import { api, openApp, restartCore } from './stack';

const pending = async (page: Page) =>
  (await api(page.request, 'GET', '/api/v1/survey/pending')).survey;

async function openSurvey(page: Page, id: string) {
  await expect
    .poll(() => pending(page), { timeout: 15_000 })
    .toMatchObject({ survey_id: id });
  await openApp(page, '/home');
  const card = page.locator('[data-survey-widget]');
  await expect(
    card.getByRole('heading', { name: /^What could we improve\?/ }),
  ).toBeVisible({ timeout: 15_000 });
  return card;
}

test('retry the first reply survey after a rejected submission without losing the answer', async ({
  page,
  request,
}) => {
  const bot = await createBot(request, 'First delivery');
  expect(await reply(request, bot, '501', 'first')).toBe('e2e echo: first');
  const id = 'first_bot_response_success';
  const card = await openSurvey(page, id);
  const submit = card.getByRole('button', { name: 'Submit' });
  const note = card.getByRole('textbox');
  await expect(submit).toBeDisabled();
  await note.fill('Route orders 北区');
  await card.getByRole('button', { name: 'Minimize survey' }).click();
  await page.getByRole('button', { name: 'Open survey' }).click();
  await submit.click();
  await expect(card.getByRole('alert')).toBeVisible();
  await expect(note).toHaveValue('Route orders 北区');
  expect((await pending(page)).survey_id).toBe(id);
  await submit.click();
  await expect(card.getByRole('status')).toHaveText(
    'Thanks for your feedback!',
  );
  expect(await pending(page)).toBeNull();
});

test('the twentieth reply opens one new survey which stays dismissed across restart', async ({
  page,
  request,
}) => {
  const bot = await createBot(request, 'Milestone');
  for (let count = 2; count <= 20; count++) {
    const text = 'item ' + count;
    expect(await reply(request, bot, String(501 + count), text)).toBe(
      'e2e echo: ' + text,
    );
    if (count === 19) expect(await pending(page)).toBeNull();
  }
  const card = await openSurvey(page, 'bot_response_success_20');
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith('/api/v1/survey/dismiss')),
    card.getByRole('button', { name: 'Close', exact: true }).click(),
  ]);
  expect((await response.json()).code).toBe(0);
  await expect(card).toHaveCount(0);
  expect(await pending(page)).toBeNull();
  await page.goto('about:blank');
  await restartCore();
  await openApp(page, '/home');
  await expect(page).toHaveURL('/home/bots');
  await expect(
    page.getByRole('main').getByRole('link', { name: /Milestone/ }),
  ).toBeVisible();
  await expect(page.locator('[data-survey-widget]')).toHaveCount(0);
  expect(await pending(page)).toBeNull();
  expect(await reply(request, bot, '560', 'after')).toBe('e2e echo: after');
});

test('deliver the trimmed sidebar feedback once and open an empty editor afterward', async ({
  page,
}) => {
  await openApp(page, '/home');
  const open = async () => {
    await page.getByRole('button', { name: /admin@langbot\.test/i }).click();
    await page.getByRole('menuitem', { name: 'Feedback', exact: true }).click();
  };
  await open();
  const dialog = page.getByRole('dialog', { name: 'User Feedback' });
  await dialog.getByRole('textbox').fill('   Improve routing   ');
  await dialog.getByRole('button', { name: 'Submit feedback' }).click();
  await expect(page.getByText('Feedback submitted. Thanks!')).toBeVisible();
  await expect(dialog).toHaveCount(0);
  await open();
  await expect(dialog.getByRole('textbox')).toHaveValue('');
});
