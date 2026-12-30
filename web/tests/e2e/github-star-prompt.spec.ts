import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

async function mockExecutions(page: Page, total: () => number) {
  await page.route('**/api/v1/monitoring/executions?*', (route) => {
    const params = new URL(route.request().url()).searchParams;
    if (params.get('mode') !== 'real' || params.get('limit') !== '1')
      return route.fallback();
    const handled = params.get('source') === 'agent' ? 100 : total() - 100;
    return route.fulfill({ json: { code: 0, data: { total: handled } } });
  });
}

test('each milestone appears once and links to more ways to support', async ({
  page,
}) => {
  await page.clock.install();
  await installLangBotApiMocks(page, { authenticated: true });
  let total = 500;
  await mockExecutions(page, () => total);
  await page.goto('/home/monitoring?keep=1');
  await expect(page.getByRole('main').first()).toBeVisible();
  await page.clock.fastForward(9000);
  const prompt = page.getByRole('dialog', { name: /events handled/ });
  await expect(prompt).toHaveAccessibleName('500 events handled');
  await expect(
    prompt.getByRole('link', { name: /GitHub Star/ }),
  ).toHaveAttribute('href', 'https://github.com/langbot-app/LangBot');
  await prompt.getByRole('button', { name: 'Close' }).click();

  await page.clock.fastForward(9000);
  await expect(prompt).toHaveCount(0);
  total = 1000;
  await page.clock.fastForward(15 * 60_000);
  await expect(prompt).toHaveAccessibleName('1,000 events handled');
  await prompt.getByRole('link', { name: 'More ways to support' }).click();
  await expect(page).toHaveURL(/keep=1&action=showSupportLangBot/);
  await expect(
    page.getByRole('link', { name: 'GitHub Sponsors' }),
  ).toBeVisible();
  await expect(prompt).toHaveCount(0);
});

test('a narrow screen shows both actions and reloading does not repeat the prompt', async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 680 });
  await page.clock.install();
  await installLangBotApiMocks(page, {
    authenticated: true,
    language: 'zh-Hans',
  });
  await mockExecutions(page, () => 1000);
  await page.goto('/home/monitoring');
  await expect(page.getByRole('main').first()).toBeVisible();
  await page.clock.fastForward(9000);
  const prompt = page.getByRole('dialog', { name: '已处理 1,000 个事件' });
  await expect(
    prompt.getByRole('link', { name: /GitHub Star/ }),
  ).toBeInViewport({ ratio: 1 });
  await expect(
    prompt.getByRole('link', { name: '更多支持方式' }),
  ).toBeInViewport({ ratio: 1 });
  await page.reload();
  await expect(page.getByRole('main').first()).toBeVisible();
  await page.clock.fastForward(9000);
  await expect(prompt).toHaveCount(0);
});
