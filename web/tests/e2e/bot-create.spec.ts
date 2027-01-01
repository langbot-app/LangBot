import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

async function openBotForm(page: Page, language = 'en-US') {
  await installLangBotApiMocks(page, { authenticated: true, language });
  await page.goto('/home/bots?id=new');
  const adapter = page.getByTestId('adapter-gallery').getByRole('button', {
    name: /Playwright/,
  });
  await expect(adapter).toBeVisible();
  return {
    adapter,
    name: page.locator('input[name="name"]'),
    description: page.locator('input[name="description"]'),
    submit: page.locator('[data-guide="bot-submit"]'),
  };
}

for (const {
  language,
  processors,
  bots,
  cancel,
  discard,
  required,
  tooLong,
} of [
  {
    language: 'en-US',
    processors: 'Create Processors',
    bots: 'Create Bots',
    cancel: 'Cancel',
    discard: 'Discard draft',
    required: 'Bot name cannot be empty',
    tooLong: 'Must be at most 255 characters',
  },
  {
    language: 'zh-Hans',
    processors: '创建 处理器',
    bots: '创建 机器人',
    cancel: '取消',
    discard: '放弃草稿',
    required: '机器人名称不能为空',
    tooLong: '不能超过 255 个字符',
  },
]) {
  test(`bot draft can be kept or discarded on sidebar navigation (${language})`, async ({
    page,
  }) => {
    const { adapter, name, description } = await openBotForm(page, language);
    await adapter.click();
    await name.fill('QA-unsaved-draft');
    await description.fill('Support team');
    const leave = page.getByRole('button', { name: processors, exact: true });
    await leave.click();
    const dialog = page.getByRole('dialog', { name: discard });
    await expect(dialog).toBeVisible();
    await dialog.getByRole('button', { name: cancel }).click();
    await expect(name).toHaveValue('QA-unsaved-draft');
    await expect(description).toHaveValue('Support team');

    await leave.click();
    await dialog.getByRole('button', { name: discard }).click();
    await expect(
      page.locator('[data-processor-kind="pipeline"]'),
    ).toBeVisible();
    await page.getByRole('button', { name: bots, exact: true }).click();
    await expect(name).toHaveValue('');
    await expect(description).toHaveValue('');
  });

  test(`bot creation validates the name before sending a request (${language})`, async ({
    page,
  }) => {
    const { adapter, name, submit } = await openBotForm(page, language);
    const posted: string[] = [];
    page.on('request', (request) => {
      if (
        request.method() === 'POST' &&
        request.url().endsWith('/platform/bots')
      ) {
        posted.push(request.postDataJSON().name);
      }
    });
    await adapter.click();
    for (const [value, error] of [
      ['   ', required],
      ['', required],
      ['\u0085', required],
      ['\u001c', required],
      ['\u001d', required],
      ['\u001e', required],
      ['\u001f', required],
      ['\u00a0\u3000\u0085\u001c', required],
      ['a'.repeat(256), tooLong],
    ]) {
      await name.fill(value);
      await submit.click();
      await expect(name).toHaveAttribute('aria-invalid', 'true');
      await expect(page.getByText(error, { exact: true })).toBeVisible();
      expect(posted).toEqual([]);
    }

    const valid = ' ' + 'a'.repeat(253) + ' ';
    await name.fill(valid);
    await submit.click();
    await expect(page).toHaveURL(/\/home\/bots\?id=bot-1$/);
    expect(posted).toEqual([valid]);
    await page.reload();
    await expect(
      page.getByRole('heading', { name: valid.trim() }),
    ).toBeVisible();
  });
}

test('an untouched form or a restored automatic name allows leaving', async ({
  page,
}) => {
  const { adapter, name } = await openBotForm(page);
  const leave = page.getByRole('button', {
    name: 'Create Processors',
    exact: true,
  });
  await leave.click();
  await expect(page.locator('[data-processor-kind="pipeline"]')).toBeVisible();
  await page.getByRole('button', { name: 'Create Bots', exact: true }).click();
  await adapter.click();
  await expect(name).toHaveValue('Playwright Adapter');
  await name.fill('Custom bot');
  await leave.click();
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(page.getByRole('dialog')).toBeHidden();
  await name.fill('Playwright Adapter');
  await expect(name).toHaveValue('Playwright Adapter');
  await leave.click();
  await expect(page.locator('[data-processor-kind="pipeline"]')).toBeVisible();
});

for (const outcome of ['success', 'bot_apply_failed']) {
  for (const action of ['leave', 'stay']) {
    test(`bot creation respects the decision to ${action} before a delayed ${outcome} response`, async ({
      page,
    }) => {
      const { adapter, name, submit } = await openBotForm(page);
      await adapter.click();
      if (action === 'leave') await name.fill('Saved bot');
      const gate = Promise.withResolvers<void>();
      const endpoint = '/api/v1/platform/bots';
      await page.route(`**${endpoint}`, async (route) => {
        if (route.request().method() !== 'POST') return route.fallback();
        await gate.promise;
        if (outcome === 'success') return route.fallback();
        await route.fulfill({
          status: 400,
          json: {
            code: 'bot_apply_failed',
            msg: 'Could not apply configuration',
            data: { uuid: 'saved-bot' },
          },
        });
      });
      const post = page.waitForRequest(
        (r) => r.method() === 'POST' && r.url().endsWith(endpoint),
      );
      await submit.click();
      await post;
      await expect(submit).toBeDisabled();
      await page
        .getByRole('button', { name: 'Create Processors', exact: true })
        .click();
      const dialog = page.getByRole('dialog', { name: 'Leave page' });
      await expect(dialog).toContainText('The bot may still be created');
      const pipeline = page.locator('[data-processor-kind="pipeline"]');
      if (action === 'leave') {
        await dialog.getByRole('button', { name: 'Leave page' }).click();
        await expect(pipeline).toBeVisible();
        await expect(page).toHaveURL(/\/home\/agents\?id=new$/);
      } else {
        await dialog.getByRole('button', { name: 'Cancel' }).click();
        await expect(dialog).toBeHidden();
      }

      // The sidebar refresh follows both responses, even after leaving the form.
      const refresh = page.waitForResponse(
        (r) => r.request().method() === 'GET' && r.url().endsWith(endpoint),
      );
      gate.resolve();
      await refresh;
      if (action === 'leave') {
        await expect(page).toHaveURL(/\/home\/agents\?id=new$/);
        await expect(pipeline).toBeVisible();
      } else {
        const id = outcome === 'success' ? 'bot-1' : 'saved-bot';
        await expect(page).toHaveURL(`/home/bots?id=${id}`);
      }
    });
  }
}
