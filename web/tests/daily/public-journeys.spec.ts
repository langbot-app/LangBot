import { expect, test } from '@playwright/test';
import { openRunnerPage } from '../runner-onboarding';

test('revoke one integration and reload the remaining active key', async ({
  page,
}) => {
  await openRunnerPage(
    page,
    process.env.LANGBOT_RUNNER_TOKEN!,
    '/home/bots?action=showApiIntegrationSettings',
  );
  const active = page.getByRole('cell', { name: 'Keep integration' });
  const other = page.getByRole('row', { name: /Remove integration/ });
  await expect(active).toBeVisible();
  await other.getByRole('button', { name: 'Delete', exact: true }).click();
  await page
    .getByRole('alertdialog')
    .getByRole('button', { name: 'Delete', exact: true })
    .click();
  await expect(
    page.getByText('API key deleted successfully', { exact: true }),
  ).toBeVisible();
  await expect(active).toBeVisible();
  await expect(other).toHaveCount(0);
  await page.reload();
  await expect(active).toBeVisible();
  await expect(other).toHaveCount(0);
});
