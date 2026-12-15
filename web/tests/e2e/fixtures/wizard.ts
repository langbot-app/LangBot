import { expect, type Page } from '@playwright/test';

/** Pass the scenario step; ``custom`` keeps the platform-first setup. */
export async function chooseWizardScenario(page: Page, id = 'custom') {
  await page.getByTestId(`wizard-scenario-${id}`).click();
  await page.getByRole('button', { name: 'Next' }).click();
  await expect(
    page.getByRole('heading', { name: 'Select a Platform' }),
  ).toBeVisible();
}
