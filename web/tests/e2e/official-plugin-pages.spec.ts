import {
  expect,
  test,
  type FrameLocator,
  type Page,
  type Route,
} from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

test.use({ viewport: { width: 360, height: 740 }, reducedMotion: 'reduce' });

function respond(route: Route, data: unknown) {
  return route.fulfill({ json: { code: 0, data, message: 'ok' } });
}

// Mock the host API only. Exercise both official HTML files and the real Page
// SDK inside the WebUI's authenticated blob iframe.
async function openPlugin(
  page: Page,
  name: 'LongTermMemory' | 'GeneralParsers',
  handleApi: (route: Route) => Promise<void>,
) {
  await installLangBotApiMocks(page, {
    authenticated: true,
    language: 'zh-Hans',
  });
  const memory = name === 'LongTermMemory';
  const folder = memory ? 'KnowledgeEngine' : 'misc';
  const id = memory ? 'memory_console' : 'observability';
  const path = `components/pages/${id}${memory ? '/index' : ''}.html`;
  const author = 'langbot-team';
  const label = { en_US: name, zh_Hans: name };
  const installed = {
    install_source: 'marketplace',
    install_info: {},
    debug: false,
    manifest: {
      manifest: {
        metadata: { author, name, label, version: '1.0.0' },
        spec: { pages: [{ id, path, label }] },
      },
    },
  };
  const api = '**/api/v1/plugins';
  await page.route(api, (route) => respond(route, { plugins: [installed] }));
  for (const file of ['page-sdk.js', 'page-ui.css']) {
    await page.route(`${api}/_sdk/${file}`, (route) =>
      route.fulfill({
        path: `../sdk/src/langbot_plugin/assets/langbot-${file}`,
        headers: { 'Access-Control-Allow-Origin': '*' },
      }),
    );
  }
  const plugin = `${author}/${name}`;
  await page.route(`${api}/${plugin}/authenticated-assets/${path}`, (route) =>
    route.fulfill({ path: `../plugins/${folder}/${name}/${path}` }),
  );
  await page.route(`${api}/${plugin}/page-api`, handleApi);
  await page.goto(
    `/home/plugin-pages?id=${encodeURIComponent(plugin + '/' + id)}`,
  );
  await expect(page.locator('iframe')).toHaveAttribute(
    'sandbox',
    'allow-scripts allow-forms',
  );
  return page.frameLocator('iframe');
}

async function checkNarrowLayout(frame: FrameLocator) {
  const { clientWidth, scrollWidth } = await frame
    .locator('html')
    .evaluate((el) => ({
      clientWidth: el.clientWidth,
      scrollWidth: el.scrollWidth,
    }));
  expect(clientWidth).toBeLessThanOrEqual(360);
  expect(scrollWidth).toBeLessThanOrEqual(clientWidth);
}

async function dismissDialog(page: Page, frame: FrameLocator) {
  const dialog = frame.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
}

test('LongTermMemory keeps paging, deletion and audit output in the selected space', async ({
  page,
}) => {
  const scopes = ['bot-1', 'bot-2'].map((bot) => ({
    scope_key: `${bot}:group_1`,
    user_key: `${bot}:group_1`,
    user_keys: { session: `${bot}:group_1`, bot: `bot:${bot}` },
    speaker_ids: [`guest-${bot}`],
  }));
  const late = Promise.withResolvers<Route>();
  const deletes: Array<{ user_key: string }> = [];
  const frame = await openPlugin(page, 'LongTermMemory', async (route) => {
    const { endpoint, body } = route.request().postDataJSON();
    switch (endpoint) {
      case '/summary':
        return respond(route, {
          kb_entries: ['session', 'bot'].map((isolation) => ({
            id: `kb-${isolation}`,
            isolation,
            embedding_model_uuid: 'model',
          })),
          scopes,
          profile_key_count: 4,
          speaker_profile_count: 2,
          fences: [],
        });
      case '/episodes/list': {
        if (body.page === 2) return late.resolve(route);
        const hasMore = body.user_key === scopes[0].scope_key;
        const removed = deletes.some(
          (entry) => entry.user_key === body.user_key,
        );
        const count = removed ? 0 : hasMore ? body.page_size : 1;
        return respond(route, {
          episodes: Array.from({ length: count }, (_, index) => ({
            id: `episode-${index}`,
            content: `Record for ${body.user_key}`,
            status: 'active',
          })),
          total: -1,
          page: 1,
          page_size: body.page_size,
          has_more: hasMore,
        });
      }
      case '/episodes/delete':
        deletes.push(body);
        return respond(route, { deleted: true, episode_id: body.episode_id });
      case '/audit/list':
        return respond(route, {
          entries: [],
          page: 1,
          page_size: 10,
          total: 0,
        });
      case '/audit/export':
        return respond(route, {
          scope_key: body.scope_key,
          entries: [{ summary: 'Removed episode' }],
          count: 1,
        });
      default:
        throw new Error(`Unexpected memory API: ${endpoint}`);
    }
  });
  const output = frame.locator('#episodesOutput');
  await expect(frame.locator('.tab[data-tab=episodes]')).toContainText(
    '情景记忆',
  );
  await expect(output).toContainText('Record for bot-1:group_1');
  await frame.locator('#scopeDetails summary').click();
  // Draft settings cannot change the scope of a list or a destructive action.
  await frame.locator('#isolation').selectOption('bot');
  await frame.locator('#toggleRawBtn').click();
  await frame.locator('#userKey').fill('unapplied');
  await dismissDialog(page, frame);
  await frame.locator('#scopeDetails summary').click();
  await expect(frame.locator('#episodesPager')).toBeVisible();
  await frame.locator('#episodesNext').click();
  const pending = await late.promise;
  await frame.locator('#scopeSelect').selectOption({ index: 1 });
  await expect(output).toContainText('Record for bot-2:group_1');
  // The host forwards the late response asynchronously after HTTP completes.
  const root = frame.locator('html');
  await root.evaluate((el) => {
    window.addEventListener('message', ({ data }) => {
      if (data?.type === 'langbot:api:response' && data.data?.page === 2)
        el.setAttribute('data-late-received', 'true');
    });
  });
  await respond(pending, {
    episodes: [{ id: 'old', content: 'Late record' }],
    page: 2,
    page_size: 10,
    total: -1,
    has_more: false,
  });
  await expect(root).toHaveAttribute('data-late-received', 'true');
  await expect(output).toContainText('Record for bot-2:group_1');
  await expect(output).not.toContainText(/bot-1|Late record/);
  await frame.locator('#kbSelect').selectOption({ index: 1 });
  await expect(output).toContainText('Record for bot:bot-2');
  await checkNarrowLayout(frame);

  const remove = output.locator('[data-delete]');
  await remove.click();
  await dismissDialog(page, frame);
  expect(deletes).toHaveLength(0);
  await remove.click();
  await frame.locator('#confirmAction').click();
  await expect(remove).toHaveCount(0);
  expect(deletes).toMatchObject([
    {
      collection_id: 'kb-bot',
      scope_key: 'bot-2:group_1',
      user_key: 'bot:bot-2',
      episode_id: 'episode-0',
    },
  ]);
  await frame.locator('.tab[data-tab=audit]').click();
  await frame.locator('#exportAuditBtn').click();
  const preview = frame.locator('#exportOutput');
  await expect(preview).toBeVisible();
  await expect(preview).toContainText('Removed episode');
  await expect(preview).toContainText('bot-2:group_1');
  await frame.locator('#scopeSelect').selectOption({ index: 0 });
  await expect(preview).toBeEmpty();
  await frame.locator('#exportsButton').press('Home');
  await expect(frame.locator('#episodesButton')).toBeFocused();
  await expect(output).toContainText('Record for bot:bot-1');
});

test('GeneralParsers retries a failed snapshot and confirms clearing history', async ({
  page,
}) => {
  let attempts = 0;
  let clears = 0;
  const record = {
    id: 1,
    filename: '季度报告-very-long-document-name-for-a-narrow-screen.pdf',
    extension: 'pdf',
    mime_type: 'application/pdf',
    duration_ms: 410,
    text_chars: 1320,
    sections_count: 3,
  };
  const frame = await openPlugin(page, 'GeneralParsers', async (route) => {
    const { endpoint, method } = route.request().postDataJSON();
    if (endpoint === '/snapshot' && ++attempts === 1)
      return route.fulfill({
        status: 400,
        json: { code: -1, msg: 'Telemetry unavailable' },
      });
    if (endpoint === '/clear') {
      expect(method).toBe('POST');
      clears++;
    }
    const total = clears ? 0 : 1;
    return respond(route, {
      summary: {
        total_parses: total * 2,
        successful_parses: total,
        failed_parses: total,
      },
      counters: {},
      distributions: { extensions: [] },
      recent_parses: clears ? [] : [record],
      recent_errors: clears
        ? []
        : [
            {
              ...record,
              filename: 'older.pdf',
              parser_failed: true,
              parse_error: 'Unreadable trailer',
            },
          ],
    });
  });
  const clear = frame.locator('#clearBtn');
  await expect(frame.locator('#error')).toBeVisible();
  await expect(clear).toBeDisabled();
  await frame.locator('#refreshBtn').click();
  await expect(frame.locator('#records')).toContainText(record.filename);
  await expect(frame.locator('#error')).toBeHidden();
  await expect(clear).toContainText('清空');
  await checkNarrowLayout(frame);
  await frame.locator('#errorsBtn').click();
  await frame.locator('#search').fill('unreadable');
  await frame.locator('#records button').click();
  await expect(frame.getByRole('dialog')).toContainText('older.pdf');
  await expect(frame.getByRole('dialog')).toContainText('Unreadable trailer');
  await dismissDialog(page, frame);
  await clear.click();
  await dismissDialog(page, frame);
  expect(clears).toBe(0);
  await clear.click();
  await frame.locator('#confirmClear').click();
  await expect(frame.locator('#empty')).toBeVisible();
  await expect(frame.locator('#records')).toBeEmpty();
  await expect(clear).toBeDisabled();
  expect(clears).toBe(1);
});
