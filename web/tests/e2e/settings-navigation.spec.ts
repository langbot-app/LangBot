import { expect, test } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

test('the profile menu groups support with feedback and keeps direct settings links', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.goto('/home/monitoring');
  await page.getByRole('button', { name: /admin@example.com/i }).click();
  const entries = page.locator('[data-settings-entry]');
  await expect(entries).toHaveCount(6);
  const labels = await entries.allInnerTexts();
  const help = page
    .getByRole('group')
    .filter({ has: page.getByRole('menuitem', { name: 'Feedback' }) });
  await expect(help.getByRole('menuitem').last()).toHaveText('Support LangBot');
  expect((await help.getByRole('menuitem').allInnerTexts()).slice(-2)).toEqual([
    'Feedback',
    'Support LangBot',
  ]);
  await entries.first().click();
  const dialog = page.getByRole('dialog');
  const nav = dialog.getByRole('navigation').getByRole('button');
  await expect(nav).toHaveText([...labels.slice(0, -1), 'About LangBot']);
  await expect(dialog.getByTestId('workspace-assistant-records')).toBeVisible();
  await expect(dialog.getByRole('tab')).toHaveCount(2);
  await nav.nth(1).click();
  await expect(page).toHaveURL(/action=showModelSettings/);
  await expect(dialog.getByRole('tab')).toHaveCount(3);
  await dialog.getByRole('tab', { name: 'Execution' }).click();
  await expect(page).toHaveURL(/action=showExecutionEnvironmentSettings/);
  await page.goBack();
  await expect(page).toHaveURL(/action=showModelSettings/);
  await expect(dialog.getByRole('tab', { name: 'Models' })).toHaveAttribute(
    'aria-selected',
    'true',
  );
  await page.goto('/home/monitoring?action=showAssistantSettings');
  await expect(
    dialog.getByTestId('workspace-assistant-records'),
  ).toBeInViewport();
  await expect(dialog.getByRole('tab', { name: 'General' })).toHaveAttribute(
    'aria-selected',
    'true',
  );
});

test('restricted settings stay out of both menus and cannot mount via a deep link', async ({
  page,
}) => {
  const ws = makeWorkspaceEntry('viewer', 'Viewer', 'local');
  ws.permissions = ['workspace.view', 'resource.view', 'member.view'];
  await installLangBotApiMocks(page, { authenticated: true, workspaces: [ws] });
  const requests: string[] = [];
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname;
    if (
      /\/(apikeys|alerts\/settings|settings\/operation-logs|system\/storage-analysis)$/.test(
        path,
      )
    )
      requests.push(path);
  });
  await page.goto('/home/monitoring?action=showAlerts');
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByRole('tab', { name: 'General' })).toBeVisible();
  await expect(dialog.getByRole('navigation').getByRole('button')).toHaveCount(
    4,
  );
  await page.keyboard.press('Escape');
  await page.getByRole('button', { name: /admin@example.com/i }).click();
  await expect(page.locator('[data-settings-entry]')).toHaveCount(4);
  await expect(
    page.getByRole('menuitem', { name: /Operations|API Integration/ }),
  ).toHaveCount(0);
  expect(requests).toEqual([]);
});

test('incomplete service data leaves the other settings accessible', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.route('**/api/v1/workspaces/*/services/*', (r) =>
    r.fulfill({ json: { code: 0, data: {} } }),
  );
  await page.goto('/home/bots?action=showServiceSettings');
  const dialog = page.getByRole('dialog');
  await expect(
    dialog.getByText('Could not load service settings'),
  ).toBeVisible();
  await dialog.getByRole('tab', { name: 'Models', exact: true }).click();
  await expect(
    dialog.getByRole('tab', { name: 'Models', exact: true }),
  ).toHaveAttribute('aria-selected', 'true');
});

test('malformed alert settings leave a retry action inside the open panel', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  let available = false;
  await page.route('**/api/v1/alerts/settings', (r) => {
    return r.fulfill({
      json: {
        code: 0,
        data: !available
          ? {}
          : {
              enabled_instance_wide: true,
              settings: {
                enabled: true,
                email_channel: 'off',
                rules: {},
                extra_recipients: [],
                webhook_ids: [],
                muted_account_uuids: [],
                notify_resolved: true,
              },
              channels: {
                instance: { configured: false, provider: null },
                space: { supported: false, available: false, accounts: [] },
                effective_email_channel: null,
              },
              rule_catalog: [],
              recipients: [],
              webhooks: [],
            },
      },
    });
  });
  for (const resource of ['incidents', 'deliveries']) {
    await page.route('**/api/v1/alerts/' + resource + '*', (r) =>
      r.fulfill({ json: { code: 0, data: { [resource]: [] } } }),
    );
  }
  await page.goto('/home/bots?action=showAlerts');
  const dialog = page.getByRole('dialog');
  const retry = dialog
    .getByRole('alert')
    .getByRole('button', { name: 'Retry' });
  await expect(retry).toBeVisible();
  available = true;
  await retry.click();
  await expect(dialog.locator('#alerts-enabled')).toBeChecked();
  await expect(retry).toHaveCount(0);
});
