import {
  expect,
  test,
  type APIRequestContext,
  type Page,
} from '@playwright/test';
import { api, openApp, restartCore } from './stack';

const runner = 'plugin:e2e/agent-runner-qa/default';
async function agent(request: APIRequestContext, name: string) {
  const data = await api(request, 'POST', '/api/v1/agents', {
    name,
    kind: 'agent',
    supported_event_patterns: ['message.*'],
    config: {
      runner: { id: runner },
      runner_config: { [runner]: { prefix: name } },
    },
  });
  return data.uuid as string;
}

test('correct malformed event data and run an installed agent exactly once', async ({
  request,
  page,
}) => {
  const id = await agent(request, 'Returns');
  await openApp(page, `/home/agents?id=${id}`);
  const panel = page.getByRole('region', { name: 'Event Debug' });
  const run = panel.getByRole('button', { name: 'Run test' });
  await panel.getByRole('button', { name: 'Full JSON' }).click();
  const json = panel.getByRole('textbox', { name: 'Full JSON' });
  await json.fill('{');
  await expect(run).toBeDisabled();
  await expect(panel.getByRole('alert').last()).toContainText('valid JSON');
  const list = async () =>
    (await api(request, 'GET', `/api/v1/agents/${id}/runs`)).items;
  expect(await list()).toHaveLength(0);
  await json.fill(
    JSON.stringify({ text: 'Return the parcel', user_name: 'Clara' }),
  );
  await panel.getByRole('button', { name: 'Common fields' }).click();
  await expect(
    panel.getByRole('textbox', { name: 'Message content', exact: true }),
  ).toHaveValue('Return the parcel');
  await run.click();
  await expect(
    panel.getByText('Returns: Return the parcel', { exact: true }).first(),
  ).toBeVisible({ timeout: 15000 });
  await expect
    .poll(async () => (await list()).map((r: { status: string }) => r.status))
    .toEqual(['completed']);
});

test('disable reminders for one agent without changing a neighboring agent', async ({
  page,
  request,
}) => {
  const id = await agent(request, 'Morning');
  const other = await agent(request, 'Evening');
  await openApp(page, `/home/agents?id=${id}`);
  const control = page.getByRole('switch', {
    name: 'Can set reminders',
    exact: true,
  });
  await expect(control).toBeChecked();
  await control.click();
  const saved = page.waitForResponse(
    (r) =>
      r.request().method() === 'PUT' &&
      r.url().endsWith(`/api/v1/agents/${id}`),
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  expect((await (await saved).json()).code).toBe(0);
  await page.reload();
  await expect(control).not.toBeChecked();
  const read = async (uuid: string) =>
    (await api(request, 'GET', `/api/v1/agents/${uuid}`)).agent.config;
  expect((await read(id)).allow_reminders).toBe(false);
  expect((await read(other)).allow_reminders).not.toBe(false);
  expect((await read(id)).runner_config[runner].prefix).toBe('Morning');
});

async function writeSkill(
  page: Page,
  name: string,
  display: string,
  body: string,
) {
  await openApp(page, '/home/skills?action=create');
  await page.locator('#display_name').fill(display);
  await page.locator('#name').fill(name);
  await page.locator('#description').fill('Customer policy');
  await page.locator('#instructions').fill(body);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/home/skills\\?id=${name}$`));
}

test('edit a skill and verify the published instructions after restart', async ({
  page,
  request,
}) => {
  const name = 'delivery_notes';
  const path = '/api/v1/skills/' + name;
  await writeSkill(page, name, 'Delivery notes', 'Track parcel A');
  await expect(page.locator('#instructions')).toHaveValue('Track parcel A');
  await expect(page.locator('#instructions')).not.toBeEditable();
  await page.locator('#description').fill('Revised policy');
  const saved = page.waitForResponse(
    (r) => r.request().method() === 'PUT' && r.url().endsWith(path),
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  expect((await (await saved).json()).code).toBe(0);
  await restartCore();
  await page.reload();
  await expect(page.locator('#instructions')).toHaveValue('Track parcel A');
  await expect(page.locator('#description')).toHaveValue('Revised policy');
  expect((await api(request, 'GET', path)).skill).toMatchObject({
    instructions: 'Track parcel A',
    description: 'Revised policy',
  });
});

test('deleting a skill preserves a separately created neighbor', async ({
  page,
  request,
}) => {
  await writeSkill(page, 'returns_guide', 'Returns guide', 'Keep returns');
  await writeSkill(
    page,
    'discard_guide',
    'Expired guide',
    'Drop expired instructions',
  );
  await page.getByRole('button', { name: /^Delete$/ }).click();
  const removed = page.waitForResponse(
    (r) =>
      r.request().method() === 'DELETE' &&
      r.url().endsWith('/skills/discard_guide'),
  );
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /^Confirm Delete$/ })
    .click();
  expect((await (await removed).json()).code).toBe(0);
  await page.goto('/home/skills?id=returns_guide');
  await expect(page.locator('#instructions')).toHaveValue('Keep returns');
  await expect(page.getByText('Expired guide', { exact: true })).toHaveCount(0);
  const names = (await api(request, 'GET', '/api/v1/skills')).skills.map(
    (s: { name: string }) => s.name,
  );
  expect(names).toContain('returns_guide');
  expect(names).not.toContain('discard_guide');
});

test('connect a loopback MCP server and rediscover its advertised tool after reload', async ({
  page,
  request,
}) => {
  await openApp(page, '/home/mcp?id=new');
  const name = 'daily-shipping';
  await page.locator('input[name="name"]').fill(name);
  await page.locator('input[name="url"]').fill(process.env.LANGBOT_MCP_PEER!);
  await page.getByRole('button', { name: 'Submit', exact: true }).click();
  await expect(page).toHaveURL(/\/home\/mcp\?id=daily-shipping$/);
  await page.reload();
  await expect(page.locator('input[name="url"]')).toHaveValue(
    process.env.LANGBOT_MCP_PEER!,
  );
  await expect(page.getByText(/daily_shipping_status/).first()).toBeVisible({
    timeout: 15000,
  });
  const { server } = await api(request, 'GET', '/api/v1/mcp/servers/' + name);
  expect(server.extra_args.url).toBe(process.env.LANGBOT_MCP_PEER);
  expect(server.enable).toBe(true);
});

test('revoke a single plugin permission and keep other grants after reopening', async ({
  page,
  request,
}) => {
  const path = '/api/v1/plugins/e2e/agent-runner-qa/permissions';
  const read = async () =>
    (await api(request, 'GET', path)).permissions as Array<{
      id: string;
      granted: boolean;
    }>;
  const before = (await read())
    .filter((p) => p.granted)
    .map((p) => p.id)
    .sort();
  expect(before).toContain('bot.message.send');
  await openApp(page, '/home/extensions?id=e2e%2Fagent-runner-qa');
  const panel = page.getByRole('button', { name: /^Plugin permissions/ });
  await panel.click();
  const send = page.getByRole('checkbox', { name: /bot\.message\.send/ });
  await expect(send).toBeChecked();
  await send.uncheck();
  const refreshed = page.waitForResponse(
    (r) => r.request().method() === 'GET' && r.url().endsWith(path),
  );
  const result = page.waitForResponse(
    (r) => r.request().method() === 'PUT' && r.url().endsWith(path),
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  expect((await (await result).json()).code).toBe(0);
  expect((await (await refreshed).json()).code).toBe(0);
  await expect(send).not.toBeChecked();
  await page.reload();
  await panel.click();
  await expect(send).not.toBeChecked();
  expect(
    (await read())
      .filter((p) => p.granted)
      .map((p) => p.id)
      .sort(),
  ).toEqual(before.filter((id) => id !== 'bot.message.send'));
});
