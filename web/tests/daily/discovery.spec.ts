import { chooseWizardScenario } from '../e2e/fixtures/wizard';
import { test, expect, type Page } from './observed';
import { api, openApp, restartCore } from './stack';

const plugin = '/api/v1/plugins/e2e/DeliveryDesk/config';
const detail = '/home/extensions?id=e2e%2FDeliveryDesk';
const runner = process.env.LANGBOT_DISCOVERY_RUNNER!;
const recommended = process.env.LANGBOT_DISCOVERY_MODEL!;
const settings = '/home?action=showModelSettings';

async function tools(page: Page) {
  const [response] = await Promise.all([
    page.waitForResponse((r) => new URL(r.url()).pathname === '/api/v1/tools'),
    openApp(page, detail),
  ]);
  const available: { name: string }[] = (await response.json()).data.tools;
  const matches = available.filter((row) =>
    row.name.includes('qa_boundary_tool'),
  );
  expect(matches).toHaveLength(1);
  return matches[0].name;
}

const add = (page: Page) =>
  page.getByRole('button', { name: 'Add Tool', exact: true });
const picker = (page: Page) =>
  page.getByRole('dialog', { name: /^Select tools$/i });

test('match healthy and unavailable badges to the synced model identities', async ({
  page,
}) => {
  const [response] = await Promise.all([
    page.waitForResponse((r) =>
      r.url().endsWith('/api/v1/system/model-availability'),
    ),
    openApp(page, settings),
  ]);
  expect(await response.json()).toMatchObject({
    code: 0,
    data: {
      models: [
        {
          uuid: recommended,
          model_id: 'dispatch-ready',
          availability: { up: true },
        },
        { model_id: 'dispatch-slow', availability: { up: false } },
      ],
    },
  });
  const provider = page
    .locator('[data-slot="card"]')
    .filter({ hasText: 'LangBot Models' });
  const row = (name: string) =>
    provider
      .locator('div[data-slot="popover-trigger"]')
      .filter({ hasText: name });
  await expect(
    row('dispatch-ready').getByLabel('Available at last check', {
      exact: true,
    }),
  ).toBeVisible();
  await expect(
    row('dispatch-slow').getByLabel('Unavailable at last check', {
      exact: true,
    }),
  ).toBeVisible();
});

test('cancelling a plugin tool selection leaves the original configuration intact', async ({
  page,
  request,
}) => {
  const name = await tools(page);
  const before = await api(request, 'GET', plugin);
  await add(page).click();
  const checkbox = picker(page).getByRole('checkbox', {
    name: 'Select ' + name,
    exact: true,
  });
  await checkbox.click();
  await expect(checkbox).toBeChecked();
  await picker(page).getByRole('button', { name: 'Cancel' }).click();
  await add(page).click();
  await expect(checkbox).not.toBeChecked();
  expect(await api(request, 'GET', plugin)).toEqual(before);
});

test('persist a single installed tool through Core restart and enumerate it again', async ({
  page,
  request,
}) => {
  const name = await tools(page);
  await add(page).click();
  await picker(page)
    .getByRole('checkbox', { name: 'Select ' + name, exact: true })
    .click();
  await picker(page).getByRole('button', { name: 'Confirm' }).click();
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) => r.request().method() === 'PUT' && r.url().endsWith(plugin),
    ),
    page.getByRole('button', { name: 'Save Config', exact: true }).click(),
  ]);
  expect((await response.json()).code).toBe(0);
  await expect
    .poll(
      async () =>
        (await api(request, 'GET', '/api/v1/plugins')).plugins.find(
          (item: { manifest: { manifest: { metadata: { name: string } } } }) =>
            item.manifest.manifest.metadata.name === 'DeliveryDesk',
        )?.status,
      { timeout: 30000 },
    )
    .toBe('initialized');
  await page.goto('about:blank');
  await restartCore();
  expect(await tools(page)).toBe(name);
  await add(page).click();
  await expect(
    picker(page).getByRole('checkbox', { name: 'Select ' + name, exact: true }),
  ).toBeChecked();
  expect((await api(request, 'GET', plugin)).config.selected_tools).toEqual([
    name,
  ]);
});

test('the wizard chooses the first ranked model before enabling the HTTP Bot', async ({
  page,
  request,
}) => {
  await openApp(page, '/wizard');
  await chooseWizardScenario(page);
  await page.getByRole('button', { name: 'HTTP Bot', exact: true }).click();
  const draft = page.waitForResponse(
    (r) =>
      r.request().method() === 'PUT' &&
      r.url().endsWith('/api/v1/system/wizard/progress') &&
      !!r.request().postDataJSON().created_bot_uuid,
  );
  await page
    .getByRole('button', { name: 'Confirm, Create Bot', exact: true })
    .click();
  const enable = page.getByRole('button', {
    name: 'Save & Enable Bot',
    exact: true,
  });
  await expect(enable).toBeVisible();
  expect((await (await draft).json()).code).toBe(0);
  const progress = (await api(request, 'GET', '/api/v1/system/info'))
    .wizard_progress;
  const chat = '/api/v1/pipelines/' + progress.created_pipeline_uuid;
  const bot = '/api/v1/platform/bots/' + progress.created_bot_uuid;
  expect((await api(request, 'GET', bot)).bot.enable).toBe(false);
  const [choice, save, enabled] = await Promise.all([
    page.waitForResponse((r) =>
      r.url().endsWith('/api/v1/system/wizard/recommended-model'),
    ),
    page.waitForResponse(
      (r) => r.request().method() === 'PUT' && r.url().endsWith(chat),
    ),
    page.waitForResponse(
      (r) => r.request().method() === 'PUT' && r.url().endsWith(bot),
    ),
    enable.click(),
  ]);
  expect((await choice.json()).data).toMatchObject({
    uuid: recommended,
    name: 'dispatch-ready',
  });
  expect((await save.json()).code).toBe(0);
  expect((await enabled.json()).code).toBe(0);
  const config = (await api(request, 'GET', chat)).pipeline.config.ai;
  expect(config.runner.id).toBe(runner);
  expect(config.runner_config[runner].model.primary).toBe(recommended);
  expect((await api(request, 'GET', bot)).bot.enable).toBe(true);
  await expect(
    page.getByRole('button', { name: 'Re-save Configuration' }),
  ).toBeVisible();
});
