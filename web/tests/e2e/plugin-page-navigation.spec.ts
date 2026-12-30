import { expect, test } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

function plugin(name: string, pages: string[]) {
  return {
    install_source: 'marketplace',
    install_info: {},
    debug: false,
    manifest: {
      manifest: {
        metadata: { author: 'qa', name, label: { en_US: name }, version: '1' },
        spec: {
          pages: pages.map((id) => ({ id, path: `pages/${id}.html` })),
        },
      },
    },
  };
}

test('plugin pages stay reachable from the collapsed rail with missing and broken icons', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    storage: { sidebar_state: 'false' },
  });
  await page.route('**/api/v1/plugins', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          plugins: [
            plugin('Reports', ['Overview', 'History']),
            plugin('Utilities', ['Tools']),
          ],
        },
      },
    }),
  );
  await page.route('**/api/v1/plugins/qa/Reports/authenticated-icon', (route) =>
    route.fulfill({ contentType: 'image/png', body: 'broken image' }),
  );
  await page.route(
    '**/api/v1/plugins/qa/Utilities/authenticated-icon',
    (route) => route.fulfill({ status: 404 }),
  );
  await page.route('**/api/v1/plugins/qa/*/authenticated-assets/**', (route) =>
    route.fulfill({ contentType: 'text/html', body: '<main>Report</main>' }),
  );

  await page.goto('/home/bots');
  const sidebar = page.locator('[data-slot="sidebar-inner"]');
  const reports = sidebar.getByRole('button', { name: 'Reports', exact: true });
  const tools = sidebar.getByRole('button', { name: 'Tools', exact: true });
  await expect(reports.locator('svg')).toBeVisible();
  await expect(tools.locator('svg')).toBeVisible();
  await reports.click();
  const history = page.getByRole('menuitem', { name: 'History' });
  await expect(history).toBeVisible();
  await history.click();
  await expect(page).toHaveURL(
    /\/home\/plugin-pages\?id=qa%2FReports%2FHistory$/,
  );
  await expect(history).toBeHidden();
  await expect(reports).toHaveAttribute('data-active', 'true');
  await reports.press('Enter');
  await expect(history).toHaveAttribute('aria-current', 'page');
  await page.keyboard.press('Escape');
  await expect(history).toBeHidden();

  await tools.click();
  await expect(page).toHaveURL(
    /\/home\/plugin-pages\?id=qa%2FUtilities%2FTools$/,
  );
  await expect(tools).toHaveAttribute('aria-current', 'page');
  await page.locator('[data-slot="sidebar-trigger"]').click();
  await expect(reports).toHaveAttribute('aria-expanded', 'false');
  await reports.click();
  await expect(reports).toHaveAttribute('aria-expanded', 'true');
  await sidebar.getByText('Overview', { exact: true }).click();
  await expect(page).toHaveURL(
    /\/home\/plugin-pages\?id=qa%2FReports%2FOverview$/,
  );
});
