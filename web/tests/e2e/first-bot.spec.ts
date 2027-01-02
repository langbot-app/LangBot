import { expect, test } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

const firstBot = 'Create your first bot';

test('the empty bot list offers setup only after loading and until the first bot is created', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const pending = Promise.withResolvers<void>();
  await page.route('**/api/v1/platform/bots', async (route) => {
    await pending.promise;
    await route.fallback();
  });
  await page.goto('/home/bots');
  const create = page.getByRole('button', { name: firstBot });
  const header = page.getByRole('button', { name: 'Create Bots', exact: true });
  await expect(header).toBeDisabled();
  await expect(create).toHaveCount(0);
  pending.resolve();
  await expect(create).toBeVisible();
  await create.press('Enter');
  await expect(page).toHaveURL(/\/home\/bots\?id=new$/);
  await page
    .getByTestId('adapter-gallery')
    .getByRole('button', { name: /Playwright Adapter/ })
    .click();
  await page.locator('input[name="name"]').fill('My first bot');
  await page.getByRole('button', { name: 'Submit', exact: true }).click();
  await expect(page.locator('[data-sidebar-guide="bots"]')).toContainText(
    'My first bot',
  );
  await expect(create).toHaveCount(0);
  await expect(header).toBeEnabled();
});

test('first bot setup closes the collapsed sidebar popover', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    storage: { sidebar_state: 'false' },
  });
  await page.goto('/home/bots');
  await page.locator('[data-sidebar-guide="bots"] button').first().click();
  const popover = page.getByRole('dialog').filter({ hasText: firstBot });
  await popover.getByRole('button', { name: firstBot }).click();
  await expect(popover).toBeHidden();
  await expect(page.getByTestId('adapter-gallery')).toBeVisible();
});

for (const reason of ['read-only access', 'zero quota']) {
  test(`the empty bot list hides setup with ${reason}`, async ({ page }) => {
    const workspace = {
      ...makeWorkspaceEntry('workspace-playwright', 'Test'),
      limitation: { max_bots: reason === 'zero quota' ? 0 : 1 },
    };
    if (reason === 'read-only access') {
      workspace.permissions = ['workspace.view', 'resource.view'];
      workspace.membership.role = 'viewer';
    }
    await installLangBotApiMocks(page, {
      authenticated: true,
      workspaces: [workspace],
    });
    const botsLoaded = page.waitForResponse('**/api/v1/platform/bots');
    await page.goto('/home/bots');
    await botsLoaded;
    const section = page.locator('[data-sidebar-guide="bots"]');
    await expect(section.getByText('No items')).toBeVisible();
    if (reason === 'zero quota') {
      await expect(section.getByLabel(/Bots limit \(0\)/)).toBeVisible();
    }
    await expect(section.getByRole('button', { name: firstBot })).toHaveCount(
      0,
    );
  });
}
