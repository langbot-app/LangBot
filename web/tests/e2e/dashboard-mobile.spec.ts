import { expect, test } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

for (const width of [375, 430]) {
  test(`dashboard filters fit mobile ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 812 });
    await installLangBotApiMocks(page, { authenticated: true });
    await page.goto('/home/monitoring');
    // One row: the content starts right below it.
    const time = page.locator('#monitoring-filter-time');
    const filters = page.getByTestId('monitoring-filters');
    const refresh = page.getByRole('button', { name: 'Refresh Data' });
    await expect(filters).toBeVisible();
    const top = (await time.boundingBox())!.y;
    for (const control of [filters, refresh]) {
      const box = (await control.boundingBox())!;
      expect(Math.abs(box.y - top)).toBeLessThan(6);
      expect(box.x + box.width).toBeLessThanOrEqual(width);
    }
    await filters.click();
    const panel = page.getByRole('dialog', { name: 'Filters' });
    const bot = panel.getByRole('combobox', { name: 'Bot', exact: true });
    await expect(bot).toBeVisible();
    const box = (await panel.boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(width);

    // What narrows the data down is counted, and one press resets it.
    await panel.locator('#monitoring-filter-status').click();
    await page.getByRole('option', { name: 'Failed', exact: true }).click();
    await expect(filters).toContainText('1');
    expect(Math.abs((await refresh.boundingBox())!.y - top)).toBeLessThan(6);
    await panel
      .getByRole('button', { name: 'Reset Filters', exact: true })
      .click();
    await expect(filters).not.toContainText('1');
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(width);
  });
}

test('active filters can be removed one by one', async ({ page }) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.goto('/home/monitoring');
  await page.getByTestId('monitoring-filters').click();
  await page.locator('#monitoring-filter-status').click();
  await page.getByRole('option', { name: 'Failed', exact: true }).click();
  await page.locator('#monitoring-filter-mode').click();
  await page.getByRole('option', { name: 'Debug only', exact: true }).click();
  await page.keyboard.press('Escape');
  await page.getByRole('button', { name: 'Remove filter: Failed' }).click();
  await expect(
    page.getByRole('button', { name: 'Remove filter: Debug only' }),
  ).toBeVisible();
  await expect(page.getByTestId('monitoring-filters')).toContainText('1');
});

test('dashboard filters a bot and failed runs, then hands off only aggregate data', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
    storage: { 'langbot-assistant-open': 'false' },
    monitoringData: {
      overview: { active_sessions: 3 },
      messages: [
        {
          id: 'x',
          timestamp: new Date().toISOString(),
          role: 'user',
          status: 'error',
          message_content: 'private message',
          bot_id: 'sample-bot',
        },
      ],
      llmCalls: [],
      toolCalls: [],
      embeddingCalls: [],
      errors: [],
      sessions: [],
      totalCount: {
        messages: 1,
        llmCalls: 0,
        toolCalls: 0,
        embeddingCalls: 0,
        errors: 0,
        sessions: 0,
      },
    },
  });
  await page.route('**/api/v1/platform/bots', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          bots: [
            {
              uuid: 'sample-bot',
              name: 'Example',
              adapter: 'playwright-adapter',
              enable: true,
            },
          ],
        },
      },
    }),
  );
  const turns: string[] = [];
  page.on('request', (r) => {
    if (r.url().includes('/turn/stream')) turns.push(r.url());
  });
  await page.goto('/home/monitoring');
  const bot = page
    .getByTestId('dashboard-bots')
    .getByRole('button', { name: /Example/ });
  const filtered = page.waitForRequest((r) => {
    const url = new URL(r.url());
    return (
      url.pathname.endsWith('/monitoring/executions') &&
      url.searchParams.get('botId') === 'sample-bot' &&
      url.searchParams.get('status') === 'failed'
    );
  });
  await bot.click();
  await expect(bot).toHaveAttribute('aria-pressed', 'true');
  await page.getByTestId('metric-failed').click();
  const range = new URL((await filtered).url()).searchParams;
  await expect(page.getByTestId('dashboard-records')).toBeInViewport();
  await expect(page.getByTestId('monitoring-filters')).toContainText('2');
  await page.getByTestId('assistant-review').click();
  const composer = page.locator('[data-assistant-panel] textarea');
  await expect(composer).toHaveValue(/sample-bot.*failed.*Executions 1/);
  await expect(composer).not.toHaveValue(/private message/);
  expect(await composer.inputValue()).toContain(range.get('startTime')!);
  expect(turns).toHaveLength(0);
  await bot.click();
  await expect(bot).toHaveAttribute('aria-pressed', 'false');
  await page.getByTestId('metric-tokens').click();
  await expect(
    page.getByTestId('dashboard-records').getByRole('tab', { selected: true }),
  ).toContainText('Token');
});

test('searching a large processor list keeps earlier selections across groups', async ({
  page,
}) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await installLangBotApiMocks(page, { authenticated: true });
  const agents = Array.from({ length: 22 }, (_, i) => ({
    uuid: 'processor-' + i,
    name: 'Department ' + i,
    kind: i % 2 === 0 ? 'pipeline' : 'agent',
  }));
  await page.route('**/api/v1/agents', (route) =>
    route.fulfill({ json: { code: 0, data: { agents } } }),
  );
  await page.goto('/home/monitoring?view=records');
  await page.getByTestId('monitoring-filters').click();
  const button = page.locator('#monitoring-filter-processor');
  await button.click();
  const popup = page.getByRole('dialog', { name: 'Processor' });
  const search = popup.getByRole('searchbox');
  for (const index of [20, 21]) {
    await search.fill('department ' + index);
    const result = popup.getByRole('checkbox', {
      name: agents[index].name,
      exact: true,
    });
    await result.check();
    await expect(result).toBeChecked();
  }
  await expect(button).toContainText('2');
  await page.keyboard.press('Escape');
  await button.click();
  await expect(search).toHaveValue('');
  await expect(popup.getByRole('checkbox', { checked: true })).toHaveCount(2);
  expect((await popup.boundingBox())!.width).toBeLessThanOrEqual(375);
});

test('long error records expand from the keyboard without clipping on a phone', async ({
  page,
}) => {
  await page.setViewportSize({ width: 375, height: 780 });
  const messageId = '01234567-89ab-cdef-0123-456789abcdef';
  await installLangBotApiMocks(page, {
    authenticated: true,
    monitoringData: {
      overview: { active_sessions: 1 },
      messages: [],
      llmCalls: [],
      toolCalls: [],
      embeddingCalls: [],
      sessions: [],
      errors: [
        {
          id: 'timeout',
          message_id: messageId,
          timestamp: new Date().toISOString(),
          error_type: 'TimeoutError',
          error_message: 'No response after 12 seconds',
          bot_name: 'Store support',
          pipeline_name: 'Returns and exchanges',
          session_id: 'user-contact-session',
          stack_trace: 'Trace ' + messageId.repeat(3),
        },
      ],
      totalCount: {
        messages: 0,
        llmCalls: 0,
        toolCalls: 0,
        embeddingCalls: 0,
        sessions: 0,
        errors: 1,
      },
    },
  });
  await page.goto('/home/monitoring?view=records');
  const records = page.getByTestId('dashboard-records');
  await records.getByRole('tab', { name: 'Error Logs' }).click();
  const toggle = records.getByRole('button', { name: /TimeoutError/ });
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await toggle.press('Enter');
  await expect(records.getByText(messageId, { exact: true })).toBeVisible();
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  expect(
    await records
      .getByRole('tabpanel')
      .evaluate((panel) => panel.scrollWidth <= panel.clientWidth),
  ).toBe(true);
  await toggle.press('Space');
  await expect(records.getByText(messageId, { exact: true })).toHaveCount(0);
});
