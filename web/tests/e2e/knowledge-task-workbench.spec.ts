import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

async function workbench(page: Page) {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
    storage: { 'langbot-assistant-open': 'false' },
  });
  const mock = (path: string, data: unknown) =>
    page.route('**/api/v1/' + path, (route) =>
      route.fulfill({ json: { code: 0, data } }),
    );
  await mock('provider/models/llm', {
    models: [
      {
        uuid: 'model',
        name: 'Tools',
        provider_uuid: 'example',
        abilities: ['func_call'],
      },
    ],
  });
  const writes: string[] = [];
  page.on('request', (request) => {
    if (
      request.method() !== 'GET' &&
      /\/(assistant\/conversations|knowledge\/bases|schedules)(\/|\?|$)/.test(
        request.url(),
      )
    )
      writes.push(request.url());
  });
  return { mock, writes };
}

const service = {
  uuid: 'report',
  name: 'Morning report',
  status: 'active',
  enabled: true,
  owner_type: 'user',
  schedule_type: 'interval',
  interval_seconds: 3600,
  timezone: 'Asia/Shanghai',
  action_type: 'agent',
  action_spec: {
    type: 'agent',
    agent_uuid: 'worker',
    prompt_template: 'Private instructions',
  },
  last_run_status: 'failed',
  recent_runs_json: [{ status: 'failed' }],
};

test('a schedule deep link can retry a history load and hand off just the failed run ID', async ({
  page,
}) => {
  const { mock, writes } = await workbench(page);
  await mock('schedules?*', { schedules: [service] });
  await mock('schedules/report/runs*', {
    runs: [
      {
        uuid: 'run-05',
        task_uuid: 'report',
        status: 'failed',
        result_summary: 'Private result',
        error_message: 'Private error',
      },
    ],
  });
  await page.route(
    '**/api/v1/schedules/report/runs*',
    (route) =>
      route.fulfill({
        json: { code: 500, message: 'Offline', msg: 'Offline' },
      }),
    { times: 1 },
  );
  await page.goto('/home/schedules?task=report&tab=runs');
  const sheet = page.getByRole('dialog', { name: /Morning report/ });
  await expect(sheet.getByRole('tab', { name: 'Runs' })).toHaveAttribute(
    'data-state',
    'active',
  );
  await sheet.getByRole('button', { name: 'Retry' }).click();
  await expect(sheet.getByText('Private result')).toBeVisible();
  await page.reload();
  await expect(sheet.getByText('Private result')).toBeVisible();
  await sheet.getByTestId('assistant-diagnose').click();
  const draft = page.locator('[data-assistant-panel] textarea');
  await expect(draft).toHaveValue(/Schedule report · run run-05/);
  await expect(draft).not.toHaveValue(/Private/);
  await expect(sheet).toBeHidden();
  expect(writes).toEqual([]);
});

test('planning a schedule preserves the manual draft and does not run it', async ({
  page,
}) => {
  const { mock, writes } = await workbench(page);
  await mock('schedules?*', { schedules: [] });
  await page.goto('/home/schedules');
  await expect(page.getByText('No schedules yet')).toBeVisible();
  await expect(page.getByPlaceholder('Search schedules')).toHaveCount(0);
  await page.getByRole('button', { name: 'New schedule' }).click();
  const name = page.locator('#schedule-name');
  await name.fill('Private discussion');
  await page.getByTestId('schedule-plan').click();
  const draft = page.locator('[data-assistant-panel] textarea');
  await expect(draft).toHaveValue(/time zone/);
  await expect(draft).not.toHaveValue(/Private/);
  await expect(name).toHaveValue('Private discussion');
  expect(writes).toEqual([]);
});

test('file filters leave the open reader in place and failed imports can be diagnosed without their name', async ({
  page,
}) => {
  const { mock, writes } = await workbench(page);
  await mock('knowledge/bases/library', {
    base: {
      name: 'Library',
      uuid: 'library',
      initialized: true,
      retrieval_mode: 'full_text',
      knowledge_engine_plugin_id: 'langbot-team/LangRAG',
      knowledge_engine: {
        plugin_id: 'langbot-team/LangRAG',
        name: { en_US: 'LangRAG' },
        capabilities: ['doc_ingestion'],
      },
    },
  });
  await mock('knowledge/bases/library/files', {
    files: [
      {
        file_name: 'guide.md',
        uuid: 'guide',
        display_name: 'Guide',
        artifact_id: 'art-guide',
        status: 'completed',
      },
      { file_name: 'Private.pdf', uuid: 'missing', status: 'failed' },
    ],
  });
  await page.route(
    '**/api/v1/knowledge/bases/library/files/guide/original',
    (r) => r.fulfill({ contentType: 'text/markdown', body: '# Keep open' }),
  );
  await page.goto('/home/knowledge?id=library');
  await expect(page.getByTestId('knowledge-progress')).toHaveText(
    '1 of 2 processed',
  );
  const reader = page.getByRole('heading', { name: 'Keep open' });
  await expect(reader).toBeVisible();
  const query = page.getByPlaceholder('Find by file name');
  await query.fill('GUIDE.MD');
  const file = page.getByRole('button', { name: 'Private.pdf', exact: true });
  await expect(file).toHaveCount(0);
  await page.getByTestId('knowledge-issues').click();
  await expect(page.getByText('No matching documents')).toBeVisible();
  await expect(reader).toBeVisible();
  await page.getByRole('button', { name: 'Clear filters' }).click();
  await expect(query).toHaveValue('');
  await page.getByTestId('knowledge-issues').click();
  await file.click();
  await page.getByTestId('assistant-diagnose').click();
  const draft = page.locator('[data-assistant-panel] textarea');
  await expect(draft).toHaveValue(/file ID missing/);
  await expect(draft).not.toHaveValue(/Private|Keep open/);
  expect(writes).toEqual([]);
});

test('retrying a data-only migration keeps the original choice and one visible error', async ({
  page,
}) => {
  const { mock } = await workbench(page);
  await mock('knowledge/migration/status', {
    needed: true,
    internal_kb_count: 1,
    external_kb_count: 0,
  });
  const attempts: boolean[] = [];
  await page.route('**/api/v1/knowledge/migration/execute', (route) => {
    attempts.push(route.request().postDataJSON().install_plugin);
    return route.fulfill({ json: { code: 0, data: { task_id: 60 } } });
  });
  await mock('system/tasks/60', {
    runtime: { done: true, exception: 'Missing dependencies' },
  });
  await page.goto('/home/knowledge');
  const dialog = page.getByRole('dialog', { name: 'Knowledge Base Migration' });
  await dialog.getByRole('button', { name: 'Migrate Data Only' }).click();
  await expect(dialog.getByRole('alert')).toContainText('Missing dependencies');
  await expect(page.getByText(/Missing dependencies/)).toHaveCount(1);
  await dialog.getByRole('button', { name: 'Retry' }).click();
  await expect.poll(() => attempts).toEqual([false, false]);
});
