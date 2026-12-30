import { expect, test } from '@playwright/test';

import { installLangBotApiMocks } from './fixtures/langbot-api';

const appRoutes = [
  {
    path: '/home/bots',
    heading: 'Bots',
    bodyText: 'Create your first bot',
  },
  {
    path: '/home/agents',
    heading: 'Processors',
    bodyText: 'No processors yet',
  },
  {
    path: '/home/extensions',
    heading: 'Extensions',
    bodyText: 'No extensions installed',
  },
  {
    path: '/home/knowledge',
    heading: 'Knowledge',
    bodyText: 'No knowledge bases yet',
  },
];

test.describe('authenticated app shell', () => {
  for (const path of ['/home/mcp', '/home/plugin-pages']) {
    test(`${path} opens the installed list without a selection on mobile`, async ({
      page,
    }) => {
      await installLangBotApiMocks(page, { authenticated: true });
      await page.setViewportSize({ width: 390, height: 844 });
      await page.goto(path);
      await expect(page).toHaveURL(/\/home\/extensions$/);
      await expect(page.getByText('No extensions installed')).toBeVisible();
    });
  }

  for (const route of appRoutes) {
    test(`${route.path} renders without a backend process`, async ({
      page,
    }) => {
      await installLangBotApiMocks(page, { authenticated: true });

      await page.goto(route.path);

      await expect(page).toHaveURL(new RegExp(`${route.path}$`));
      await expect(page.getByText('Home').first()).toBeVisible();
      await expect(
        page.getByRole('button', { name: 'Dashboard' }),
      ).toBeVisible();
      await expect(page.getByText('Extensions').first()).toBeVisible();
      await expect(page.getByText(route.heading).first()).toBeVisible();
      await expect(page.getByText(route.bodyText)).toBeVisible();
      await expect(page.getByText('Backend unavailable')).toHaveCount(0);
    });
  }

  test('/home/monitoring loads dashboard data from mocked APIs', async ({
    page,
  }) => {
    await installLangBotApiMocks(page, { authenticated: true });

    await page.goto('/home/monitoring');

    await expect(page).toHaveURL(/\/home\/monitoring$/);
    // The unified execution view is the default entry point.
    await expect(page.getByRole('tab', { name: 'Executions' })).toHaveAttribute(
      'data-state',
      'active',
    );
    await expect(
      page.getByText('Execution Success Rate').first(),
    ).toBeVisible();
    await expect(
      page.getByRole('tab', { name: 'Message Records' }),
    ).toHaveCount(0);
    await expect(
      page.getByRole('tab', { name: 'Token Monitoring' }),
    ).toBeVisible();

    await page.getByRole('tab', { name: 'Token Monitoring' }).click();
    await expect(
      page.getByText('No token usage in the selected time range'),
    ).toBeVisible();
    await expect(page.getByText('Unable to connect to server')).toHaveCount(0);
  });

  test('/home/extensions shows plugin debug information from the backend', async ({
    page,
  }) => {
    await installLangBotApiMocks(page, { authenticated: true });

    await page.goto('/home/extensions');

    await page.getByRole('button', { name: 'Debug Info' }).click();

    await expect(page.getByText('Plugin Debug Information')).toBeVisible();
    await expect(page.getByRole('textbox', { name: 'Debug URL' })).toHaveValue(
      'ws://127.0.0.1:5300/plugin/debug',
    );
    await expect(page.getByRole('textbox', { name: 'Debug Key' })).toHaveValue(
      'test-debug-key',
    );
  });

  test('/home/skills?action=create creates a manual skill', async ({
    page,
  }) => {
    await installLangBotApiMocks(page, { authenticated: true });

    await page.goto('/home/skills?action=create');

    await expect(page).toHaveURL(/\/home\/skills\?action=create$/);
    await expect(page.getByText('Create Skill').first()).toBeVisible();
    await expect(page.getByText('Import Local Skill Directory')).toBeVisible();

    const saveButton = page.getByRole('button', { name: 'Save' });
    await expect(page.locator('#instructions')).toBeHidden();
    await expect(saveButton).toBeHidden();
    await page.getByRole('button', { name: 'Next', exact: true }).click();
    await expect(page.getByText('Skill name cannot be empty')).toBeVisible();

    await page.locator('#display_name').fill('Daily Summary');
    await page.locator('#name').fill('daily_summary');
    await page
      .locator('#description')
      .fill('Summarizes the current conversation for handoff.');
    await page.getByRole('button', { name: 'Next', exact: true }).click();
    await page
      .locator('#instructions')
      .fill('Summarize the conversation in five concise bullet points.');
    await saveButton.click();

    await expect(page).toHaveURL(/\/home\/skills\?id=daily_summary$/);
    await expect(
      page.getByRole('heading', { name: 'Daily Summary' }),
    ).toBeVisible();
    await expect(page.locator('#instructions')).toHaveValue(
      'Summarize the conversation in five concise bullet points.',
    );
    await page.getByRole('tab', { name: 'Configuration' }).click();
    await expect(page.locator('#name')).toHaveValue('daily_summary');
    await expect(page.locator('#description')).toHaveValue(
      'Summarizes the current conversation for handoff.',
    );
    const remove = page.getByRole('button', { name: 'Delete', exact: true });
    await remove.click();
    await expect(page.getByRole('dialog')).toContainText('Daily Summary');
    await page.keyboard.press('Escape');
    await expect(remove).toBeFocused();
  });
});

test('token monitoring displays structured API failures and retries the request', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  let failed = true;
  let requests = 0;
  await page.route(
    '**/api/v1/monitoring/token-statistics?**',
    async (route) => {
      requests++;
      if (failed)
        return route.fulfill({
          status: 503,
          json: { code: 1, msg: 'Token aggregation unavailable' },
        });
      await route.fallback();
    },
  );
  await page.goto('/home/monitoring');
  await page.getByRole('tab', { name: 'Token Monitoring' }).click();
  const error = page
    .getByRole('alert')
    .filter({ hasText: 'Token aggregation unavailable' });
  await expect(error).toBeVisible();
  const beforeRetry = requests;
  failed = false;
  await error.getByRole('button', { name: 'Retry', exact: true }).click();
  await expect.poll(() => requests).toBeGreaterThan(beforeRetry);
  await expect(error).toHaveCount(0);
  await expect(
    page.getByText('No token usage in the selected time range'),
  ).toBeVisible();
});
