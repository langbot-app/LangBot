import { expect, test } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

test('support links and share copy are available from personal settings', async ({
  page,
  context,
}) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  await installLangBotApiMocks(page, { authenticated: true });
  await page.goto('/home/monitoring?action=showAccountSettings');
  const dialog = page.getByRole('dialog');
  await dialog.getByRole('button', { name: 'About LangBot' }).click();
  await expect(page).toHaveURL(/action=showSupportLangBot/);
  const links = dialog.getByRole('link');
  await expect(links).toHaveCount(7);
  await expect(dialog.getByText('frontend-smoke')).toBeVisible();
  for (const [name, href] of [
    ['Changelog', 'https://langbot.app/en/changelog'],
    ['GitHub Sponsors', 'https://github.com/sponsors/langbot-app'],
    ['Afdian', 'https://ifdian.net/a/langbot'],
    ['X @langbotapp', 'https://x.com/langbotapp'],
    ['Discord', 'https://discord.gg/wdNEHETs87'],
    ['GitHub', 'https://github.com/langbot-app/LangBot'],
  ]) {
    const link = dialog.getByRole('link', { name, exact: true });
    await expect(link).toHaveAttribute('href', href);
    await expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  }
  await expect(
    dialog.getByRole('link', { name: 'Buy credits' }),
  ).toHaveAttribute(
    'href',
    /^https:\/\/space\.langbot\.app\/profile\?tab=billing(&|$)/,
  );
  const post = await dialog.getByText(/Want an AI assistant/).innerText();
  expect(post).toContain('https://langbot.app');
  await dialog.getByRole('button', { name: 'Copy post' }).click();
  await expect(dialog.getByRole('button', { name: 'Copied' })).toBeVisible();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(post);
});

for (const [language, bilibili, width] of [
  ['zh-Hans', '哔哩哔哩', 320],
  ['zh-Hant', '嗶哩嗶哩', 1280],
] as const) {
  test(
    language + ' highlights Douyin and Bilibili and keeps compact social links',
    async ({ page }) => {
      await page.setViewportSize({ width, height: 800 });
      await installLangBotApiMocks(page, { authenticated: true, language });
      await page.goto('/home/monitoring?action=showSupportLangBot');
      const dialog = page.getByRole('dialog');
      const row = dialog.getByRole('listitem').filter({ hasText: '抖音' });
      const links = row.getByRole('link');
      await expect(links).toHaveText(['抖音', bilibili, '', '']);
      for (const [label, url] of [
        ['抖音', 'https://v.douyin.com/SuPns2rcrxI/'],
        [bilibili, 'https://b23.tv/TMCIVlJ'],
        ['X @langbotapp', 'https://x.com/langbotapp'],
        ['Discord', 'https://discord.gg/wdNEHETs87'],
      ]) {
        const link = row.getByRole('link', { name: label, exact: true });
        await expect(link).toHaveAttribute('href', url);
        await expect(link).toHaveAttribute('rel', 'noopener noreferrer');
        await expect(link).toBeInViewport({ ratio: 1 });
      }
      await row.getByRole('link', { name: 'X @langbotapp' }).hover();
      await expect(page.getByRole('tooltip')).toHaveText('X @langbotapp');
    },
  );
}

test('mobile support deep link offers manual copy if clipboard access fails', async ({
  page,
}) => {
  await page.setViewportSize({ width: 375, height: 720 });
  await installLangBotApiMocks(page, {
    authenticated: true,
    language: 'zh-Hans',
  });
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', { value: undefined });
    document.execCommand = () => false;
  });
  await page.goto('/home/monitoring?action=showSupportLangBot');
  const dialog = page.getByRole('dialog');
  const navigation = dialog.getByRole('combobox', { name: '设置' });
  await expect(navigation).toBeInViewport();
  await expect(navigation).toHaveText('关于 LangBot');
  await expect(dialog.getByRole('link', { name: '更新日志' })).toHaveAttribute(
    'href',
    'https://langbot.app/zh/changelog',
  );
  await expect(dialog.getByRole('link').nth(1)).toHaveText('爱发电');
  await dialog.getByRole('button', { name: '复制文案' }).click();
  await expect(dialog.getByRole('alert')).toContainText('手动复制');
  await expect(dialog.getByText(/https:\/\/langbot.app/)).toBeVisible();
});

test('the support shortcut opens About and a pending update opens release notes', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.route('**/api/v1/system/info', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          version: 'v4.11.0',
          edition: 'community',
          wizard_status: 'completed',
          cloud_service_url: 'https://space.langbot.app',
          limitation: { max_bots: -1, max_pipelines: -1, max_extensions: -1 },
        },
      },
    }),
  );
  await page.goto('/home/monitoring');
  await page.getByRole('button', { name: /admin@example.com/i }).click();
  await page.getByRole('menuitem', { name: 'Support LangBot' }).click();
  const dialog = page.getByRole('dialog');
  await expect(
    dialog.getByRole('button', { name: 'About LangBot' }),
  ).toHaveAttribute('aria-current', 'page');
  await expect(dialog.getByText('v4.11.0')).toBeVisible();
  await dialog.getByRole('button', { name: 'New Version Available' }).click();
  const notes = page.getByRole('dialog', { name: /New Version Available/ });
  await expect(notes.getByText('Fixture item.')).toBeVisible();
  await expect(notes.and(page.locator(':focus-within'))).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(notes).toBeHidden();
  await expect(
    dialog.getByRole('link', { name: 'GitHub Sponsors' }),
  ).toBeVisible();
});
