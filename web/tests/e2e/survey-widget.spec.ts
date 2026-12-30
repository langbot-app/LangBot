import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

test('feedback keeps the draft and image on an HTTP 200 rejection until a successful retry', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    language: 'en-US',
  });
  const submissions: unknown[] = [];
  await page.route('**/api/v1/survey/feedback', (route) => {
    submissions.push(route.request().postDataJSON());
    return route.fulfill({
      status: 200,
      json:
        submissions.length === 1
          ? { code: 6, msg: 'Failed to submit feedback' }
          : { code: 0, msg: 'ok', data: null },
    });
  });
  await page.goto('/home');
  const open = async () => {
    await page.getByRole('button', { name: /admin@example\.com/i }).click();
    await page.getByRole('menuitem', { name: 'Feedback', exact: true }).click();
  };
  await open();
  const dialog = page.getByRole('dialog', { name: 'User Feedback' });
  const draft = dialog.getByRole('textbox');
  const send = dialog.getByRole('button', { name: 'Submit feedback' });
  const image =
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aX1sAAAAASUVORK5CYII=';
  const preview = dialog.getByAltText('route.png');
  const success = page.getByText('Feedback submitted. Thanks!');
  await draft.fill('  Route orders  ');
  await dialog.locator('input[type=file]').setInputFiles({
    name: 'route.png',
    mimeType: 'image/png',
    buffer: Buffer.from(image, 'base64'),
  });
  await expect(preview).toBeVisible();
  await send.click();
  await expect(
    page.getByText('Failed to submit feedback. Please try again later.'),
  ).toBeVisible();
  await expect(success).toHaveCount(0);
  await expect(draft).toHaveValue('  Route orders  ');
  await expect(preview).toBeVisible();
  await expect(send).toBeEnabled();
  expect(submissions).toEqual([
    {
      content: 'Route orders',
      attachments: [
        {
          name: 'route.png',
          mime_type: 'image/png',
          data_url: 'data:image/png;base64,' + image,
        },
      ],
    },
  ]);
  await send.click();
  await expect(success).toBeVisible();
  await expect(dialog).toHaveCount(0);
  expect(submissions).toEqual([submissions[0], submissions[0]]);
  await open();
  await expect(draft).toHaveValue('');
  await expect(preview).toHaveCount(0);
});

const survey = {
  survey_id: 'feedback',
  version: 1,
  title: { zh_Hans: 'LangBot 使用体验', en_US: 'LangBot survey' },
  description: {},
  questions: [
    {
      id: 'role',
      type: 'single_select',
      title: {
        zh_Hans: '你主要在哪里使用 LangBot？',
        en_US: 'Where do you use LangBot?',
      },
      required: true,
      options: [
        { id: 'work', label: { zh_Hans: '团队协作', en_US: 'Work' } },
        { id: 'personal', label: { zh_Hans: '个人使用', en_US: 'Personal' } },
        { id: 'community', label: { zh_Hans: '社群运营', en_US: 'Community' } },
      ],
    },
    {
      id: 'features',
      type: 'multi_select',
      title: {
        zh_Hans: '你最常用哪些功能？',
        en_US: 'Which features do you use?',
      },
      subtitle: { zh_Hans: '可多选', en_US: 'Choose all that apply' },
      required: true,
      options: [
        { id: 'chat', label: { zh_Hans: '智能对话', en_US: 'Chat' } },
        { id: 'agent', label: { zh_Hans: '智能体', en_US: 'Agents' } },
        {
          id: 'other',
          label: { zh_Hans: '其他', en_US: 'Other' },
          has_input: true,
        },
      ],
    },
    {
      id: 'note',
      type: 'text',
      title: { zh_Hans: '有什么想对我们说的吗？', en_US: 'Any suggestions?' },
      required: true,
      placeholder: { zh_Hans: '写下你的建议', en_US: 'Your feedback' },
    },
  ],
};

async function openSurvey(page: Page, language: string) {
  await page.clock.install();
  await installLangBotApiMocks(page, { authenticated: true, language });
  await page.route('**/api/v1/survey/pending', (route) =>
    route.fulfill({ json: { code: 0, data: { survey } } }),
  );
  await page.goto('/home/monitoring');
  await expect(page.getByRole('main').first()).toBeVisible();
  await page.clock.fastForward(6000);
  return page.locator('[data-survey-widget]');
}

test('survey keeps answers, retries failed submissions and offers support only after success', async ({
  page,
}) => {
  const responses: unknown[] = [];
  let dismissed = false;
  await page.setViewportSize({ width: 320, height: 650 });
  const card = await openSurvey(page, 'en-US');
  await page.route('**/api/v1/survey/respond', (route) => {
    responses.push(route.request().postDataJSON());
    return route.fulfill({
      json:
        responses.length === 1
          ? { code: 2, msg: 'Failed to submit response' }
          : { code: 0, msg: 'ok', data: null },
    });
  });
  await page.route('**/api/v1/survey/dismiss', (route) => {
    dismissed = true;
    return route.fulfill({ json: { code: 0, data: {} } });
  });
  const next = card.getByRole('button', { name: 'Next' });
  const support = card.getByRole('link', { name: 'More ways to support' });
  await expect(next).toBeDisabled();
  await expect(support).toHaveCount(0);
  await card.getByText('Work', { exact: true }).click();
  await card.getByRole('button', { name: 'Minimize survey' }).click();
  await page.getByRole('button', { name: 'Open survey' }).click();
  await expect(card.getByRole('radio', { name: 'Work' })).toBeChecked();
  await next.click();
  await card.getByRole('checkbox', { name: 'Chat' }).click();
  await card.getByText('Other', { exact: true }).click();
  await card.getByRole('textbox').fill('Tools');
  await next.click();
  const submit = card.getByRole('button', { name: 'Submit' });
  await expect(submit).toBeDisabled();
  await card.getByRole('textbox').fill('More integrations');
  await submit.click();
  await expect(card.getByRole('alert')).toBeVisible();
  await expect(support).toHaveCount(0);
  await submit.click();
  await expect(card.getByRole('status')).toHaveText(
    'Thanks for your feedback!',
  );
  expect(responses).toHaveLength(2);
  expect(responses[1]).toEqual({
    survey_id: 'feedback',
    completed: true,
    answers: {
      role: 'work',
      features: ['chat', 'other:Tools'],
      note: 'More integrations',
    },
  });
  await page.clock.fastForward(61000);
  await expect(support).toBeInViewport({ ratio: 1 });
  await support.click();
  await expect(page).toHaveURL(/action=showSupportLangBot/);
  await expect(
    page.getByRole('link', { name: 'GitHub Sponsors' }),
  ).toBeVisible();
  await expect(card).toHaveCount(0);
  expect(dismissed).toBe(false);
});

test('survey uses the WebUI language and dismisses without submitting', async ({
  page,
}) => {
  const card = await openSurvey(page, 'zh-Hans');
  await expect(card.getByText('你主要在哪里使用 LangBot？')).toBeVisible();
  const dismissed = page.waitForRequest('**/api/v1/survey/dismiss');
  await card.getByRole('button', { name: '关闭' }).click();
  expect((await dismissed).postDataJSON()).toEqual({ survey_id: 'feedback' });
  await expect(card).toHaveCount(0);
});
