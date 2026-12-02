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
