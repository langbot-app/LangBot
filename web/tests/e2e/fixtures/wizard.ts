import { expect, type Page } from '@playwright/test';

/** Pick a preset that starts with platform selection. */
export async function chooseWizardScenario(page: Page, id = 'companion') {
  await page.getByTestId(`wizard-scenario-${id}`).click();
  await page.getByRole('button', { name: 'Next' }).click();
  await expect(
    page.getByRole('heading', { name: 'Where will your bot run?' }),
  ).toBeVisible();
}
