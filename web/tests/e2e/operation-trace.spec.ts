import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

async function openLog(page: Page, language = 'en-US') {
  await installLangBotApiMocks(page, { authenticated: true, language });
  const responses = {
    governance: {
      configured_level: 1,
      configured_level_name: 'mutation',
      retention_days: 30,
      max_rows: 20000,
      dedupe_window_seconds: 60,
      supported_levels: [],
      limits: {
        min_retention_days: 1,
        max_retention_days: 3650,
        min_max_rows: 100,
        max_max_rows: 500000,
        min_dedupe_window_seconds: 0,
        max_dedupe_window_seconds: 3600,
      },
    },
    'operation-logs/filters': { actions: [], resource_types: [], actors: [] },
    'operation-logs': {
      limit: 20,
      offset: 0,
      total: 1,
      records: [
        {
          id: 1,
          action: 'create',
          action_i18n_key: 'operationTrace.actions.create',
          route: 'workspace.invitation.create',
          outcome: 'unknown',
          status_code: 499,
          changes: [],
          tampered: false,
          integrity_ok: true,
          chain_ok: true,
        },
      ],
    },
  };
  for (const [path, data] of Object.entries(responses)) {
    await page.route(
      (url) => url.pathname === `/api/v1/settings/${path}`,
      (route) => route.fulfill({ json: { code: 0, msg: 'ok', data } }),
    );
  }
  await page.goto('/home?action=showOperationTrace');
}

test('an interrupted write is displayed as an unknown outcome', async ({
  page,
}) => {
  await openLog(page);
  await expect(
    page.getByText('Outcome unknown', { exact: true }),
  ).toBeVisible();
});

test('long mobile labels leave log actions and settings navigation accessible', async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 720 });
  await openLog(page, 'es-ES');
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByText(/Nivel: Solo cambios/)).toBeVisible();
  await expect(
    dialog.getByRole('button', { name: 'Actualizar' }),
  ).toBeInViewport({ ratio: 1 });
  await dialog.getByRole('combobox', { name: 'Configuración' }).click();
  await page.getByRole('option', { name: 'Acerca de LangBot' }).click();
  await expect(page).toHaveURL(/action=showSupportLangBot/);
  await expect(
    dialog.getByRole('link', { name: 'GitHub Sponsors' }),
  ).toBeInViewport();
});
