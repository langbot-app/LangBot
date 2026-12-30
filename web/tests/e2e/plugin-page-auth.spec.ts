import { expect, test, type Page } from '@playwright/test';
import { readFileSync } from 'node:fs';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

function wrapped(data: unknown) {
  return JSON.stringify({
    code: 0,
    message: 'ok',
    data,
    timestamp: Date.now(),
  });
}

const pluginPageUrl =
  '/home/plugin-pages?id=langbot-team%2FLangRAG%2Fobservability';
const assetRoute =
  '**/api/v1/plugins/langbot-team/LangRAG/authenticated-assets/**';

async function installCloudPage(page: Page) {
  const workspace = makeWorkspaceEntry(
    'workspace-cloud',
    'Cloud Workspace',
    'cloud_projection',
  );
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [workspace],
    storage: { 'langbot-theme': 'light' },
  });

  await page.route('**/api/v1/plugins', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: wrapped({
        plugins: [
          {
            install_source: 'marketplace',
            install_info: {},
            debug: false,
            manifest: {
              manifest: {
                metadata: {
                  author: 'langbot-team',
                  name: 'LangRAG',
                  version: '0.1.9',
                  label: { en_US: 'LangRAG', zh_Hans: 'LangRAG' },
                },
                spec: {
                  pages: [
                    {
                      id: 'observability',
                      path: 'components/pages/observability.html',
                      label: { en_US: 'Observability', zh_Hans: '观测面板' },
                    },
                  ],
                },
              },
            },
          },
        ],
      }),
    });
  });

  const sdkRequests: string[] = [];
  await page.route('**/api/v1/plugins/_sdk/*', async (route) => {
    const { pathname } = new URL(route.request().url());
    const file = pathname.slice(pathname.lastIndexOf('/') + 1);
    expect(['page-ui.css', 'page-sdk.js']).toContain(file);
    expect(route.request().headers()).not.toHaveProperty('authorization');
    sdkRequests.push(file);
    await route.fulfill({
      path: `../sdk/src/langbot_plugin/assets/langbot-${file}`,
    });
  });
  return sdkRequests;
}

test('loads a Cloud plugin page through the authenticated asset route', async ({
  page,
}) => {
  const sdkRequests = await installCloudPage(page);
  let authenticatedAssetRequests = 0;
  const assetHeaders: Array<Record<string, string>> = [];
  let pageApiRequests = 0;
  await page.route(assetRoute, async (route) => {
    authenticatedAssetRequests += 1;
    assetHeaders.push(route.request().headers());
    await route.fulfill({
      status: 200,
      contentType: 'text/html',
      body: `<!doctype html><html><body><main></main><button id="save">Save</button>
          <script src="/api/v1/plugins/_sdk/page-sdk.js"></script>
          <script>
            langbot.onReady(() => {
              document.querySelector('main').innerHTML = '<h1>LangRAG Observability</h1>';
              document.querySelector('#save').addEventListener('click', async () => {
                await window.langbot.api('/settings', { enabled: true }, 'POST');
                document.body.dataset.saved = 'true';
              });
            });
          </script>
        </body></html>`,
    });
  });
  await page.route(
    '**/api/v1/plugins/langbot-team/LangRAG/page-api',
    async (route) => {
      pageApiRequests += 1;
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: wrapped({ saved: true }),
      });
    },
  );

  await page.goto(pluginPageUrl);

  const pluginFrame = page.frameLocator('iframe');
  await expect(
    pluginFrame.getByRole('heading', { name: 'LangRAG Observability' }),
  ).toBeVisible();
  await pluginFrame.getByRole('button', { name: 'Save' }).click();
  await expect(pluginFrame.locator('body')).toHaveAttribute(
    'data-saved',
    'true',
  );
  expect(authenticatedAssetRequests).toBeGreaterThan(0);
  expect(assetHeaders[0]).toMatchObject({
    authorization: 'Bearer playwright-token',
    'x-workspace-id': 'workspace-cloud',
  });
  expect(sdkRequests).toEqual(['page-sdk.js']);
  expect(
    await pluginFrame.locator('html').evaluate((root) =>
      ['bg', 'bg-card', 'text', 'text-muted', 'border', 'accent'].map((key) =>
        getComputedStyle(root)
          .getPropertyValue('--langbot-' + key)
          .trim(),
      ),
    ),
  ).toEqual(['#ffffff', '#f8fafc', '#0a0a0a', '#71717a', '#e4e4e7', '#2563eb']);
  expect(pageApiRequests).toBe(1);
  await expect(page.getByText('Loading...')).toHaveCount(0);
});

async function openLangRag(page: Page, fail = '') {
  const dir = '../plugins/KnowledgeEngine/LangRAG/components/pages';
  const translations = JSON.parse(
    readFileSync(`${dir}/i18n/en_US.json`, 'utf8'),
  );
  const api = { fail, events: 4, clears: [] as string[] };
  await installCloudPage(page);
  await page.route(assetRoute, (route) =>
    route.fulfill({ path: `${dir}/observability.html` }),
  );
  await page.route(
    '**/api/v1/plugins/langbot-team/LangRAG/page-api',
    async (route) => {
      const { endpoint, method, body } = route.request().postDataJSON();
      const reply = (data: unknown) =>
        route.fulfill({ contentType: 'application/json', body: wrapped(data) });
      if (endpoint === '/translations') return reply(translations);
      expect(['/snapshot', '/clear', '/metrics']).toContain(endpoint);
      expect(method).toBe(endpoint === '/clear' ? 'POST' : 'GET');
      if (endpoint === '/clear') {
        expect(body).toEqual({ scope: 'all' });
        api.clears.push(body.scope);
      }
      if (api.fail === endpoint) {
        return route.fulfill({ status: 503, json: { msg: 'Unavailable' } });
      }
      if (endpoint === '/metrics') {
        return reply({ body: `langrag_events ${api.events}` });
      }
      if (endpoint === '/clear') api.events = 0;
      return reply({
        scope: body.scope,
        knowledge_bases: { guide: 'Guide' },
        health: 'ok',
        persistence: { enabled: true, history_events: api.events },
      });
    },
  );
  await page.goto(pluginPageUrl);
  await expect(page.locator('iframe')).toHaveAttribute('src', /^blob:/);
  return { frame: page.frameLocator('iframe'), api, translations };
}

test('LangRAG retries a failed snapshot and keeps JSON in sync across refresh and clear', async ({
  page,
}) => {
  const { frame, api, translations } = await openLangRag(page, '/snapshot');
  const refresh = frame.locator('#refresh');
  const clear = frame.locator('#clear');
  const output = frame.locator('#export-body');
  const dialog = frame.getByRole('dialog');
  await expect(frame.locator('#status.error')).toHaveText(
    translations['statusText.refreshFailed'],
  );
  await expect(frame.locator('#snapshot-details')).toBeHidden();
  await expect(frame.locator('#health-badge')).toBeHidden();
  await expect(frame.locator('#export')).toBeDisabled();

  api.fail = '';
  await refresh.click();
  await expect(frame.locator('#health-badge')).toBeVisible();
  await expect(clear).toBeHidden();
  await frame.locator('#export').click();
  const expectSnapshot = async (scope: string, events: number) => {
    await expect(output).toBeVisible();
    await expect
      .poll(async () => JSON.parse((await output.inputValue()) || 'null'))
      .toMatchObject({ scope, persistence: { history_events: events } });
  };
  await expectSnapshot('current', 4);
  api.events = 9;
  await refresh.click();
  await expectSnapshot('current', 9);
  await frame.locator('#scope').selectOption('guide');
  await expectSnapshot('guide', 9);
  await expect(clear).toBeHidden();
  await frame.locator('#scope').selectOption('all');
  await expectSnapshot('all', 9);
  await clear.click();
  await expect(dialog).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  expect(api.clears).toEqual([]);
  await clear.click();
  await dialog.locator('#clear-confirm').click();
  await expectSnapshot('all', 0);
  await expect(frame.locator('#history')).toHaveText('0');
  expect(api.clears).toEqual(['all']);
});

test('LangRAG fits a narrow frame and moves focus from metrics to its tabs', async ({
  page,
}) => {
  const { frame } = await openLangRag(page);
  await page.locator('iframe').evaluate((iframe) => {
    iframe.style.width = '320px';
  });
  await frame.locator('[data-target="retrieval"]').click();
  await expect(frame.locator('#tab-retrieval')).toBeFocused();
  await expect(frame.locator('#panel-retrieval')).toBeVisible();
  await expect(frame.locator('[role="tab"][tabindex="0"]')).toHaveCount(1);
  await page.keyboard.press('Home');
  await expect(frame.locator('#tab-overview')).toBeFocused();
  await expect(frame.locator('#panel-overview')).toBeVisible();
  expect(
    await frame
      .locator('html')
      .evaluate((root) => root.scrollWidth <= root.clientWidth),
  ).toBe(true);
});

test('LangRAG keeps a confirmed clear distinct from a failed metrics refresh', async ({
  page,
}) => {
  const { frame, api, translations } = await openLangRag(page);
  const output = frame.locator('#export-body');
  await frame.locator('#scope').selectOption('all');
  await frame.locator('#metrics').click();
  await expect(output).toHaveValue('langrag_events 4');

  api.fail = '/metrics';
  await frame.locator('#clear').click();
  await frame.locator('#clear-confirm').click();
  await expect(frame.locator('#status.error')).toHaveText(
    translations['statusText.clearedMetricsFailed'],
  );
  await expect(output).toHaveValue('');
  await expect(frame.locator('#history')).toHaveText('0');
  api.fail = '';
  await frame.locator('#refresh').click();
  await expect(output).toHaveValue('langrag_events 0');
  expect(api.clears).toEqual(['all']);
});

test('LangRAG invalidates an unconfirmed clear until a fresh snapshot is available', async ({
  page,
}) => {
  const { frame, api, translations } = await openLangRag(page, '/clear');
  await frame.locator('#scope').selectOption('all');
  await frame.locator('#clear').click();
  await frame.locator('#clear-confirm').click();
  await expect(frame.locator('#status.error')).toHaveText(
    translations['statusText.clearFailed'],
  );
  await expect(frame.locator('#snapshot-details')).toBeHidden();
  await expect(frame.locator('#clear')).toBeHidden();
  await expect(frame.locator('#metrics')).toBeDisabled();
  await frame.locator('#refresh').click();
  await expect(frame.locator('#snapshot-details')).toBeVisible();
  await expect(frame.locator('#scope')).toHaveValue('all');
  expect(api.clears).toEqual(['all']);
});

test('Page UI follows the host theme and fits a narrow sandbox', async ({
  page,
}) => {
  const sdkRequests = await installCloudPage(page);
  await page.route(assetRoute, (route) =>
    route.fulfill({
      path: '../examples/plugin-page-ui/index.html',
    }),
  );
  await page.goto(pluginPageUrl);
  const iframe = page.locator('iframe');
  const frame = iframe.contentFrame();
  await expect(iframe).toHaveAttribute('sandbox', 'allow-scripts allow-forms');
  await expect(iframe).toHaveAttribute('src', /^blob:/);
  const root = frame.locator('html');
  await expect(root).toHaveAttribute('data-theme', 'light');
  expect(sdkRequests.sort()).toEqual(['page-sdk.js', 'page-ui.css']);

  // An opaque iframe needs its own copy of the WebUI theme tokens.
  function themeTokens(element: Element, sdk: boolean) {
    const style = getComputedStyle(element);
    // Production CSS minification changes spellings such as #FFFFFF to #fff.
    // Parse both sides with the browser and fail on missing or invalid tokens.
    function token(hostName: string, sdkName = hostName) {
      const name = sdk ? `--lb-${sdkName}` : `--${hostName}`;
      const property = hostName.includes('radius') ? 'border-radius' : 'color';
      const probe = document.createElement('span').style;
      probe.setProperty(property, style.getPropertyValue(name));
      const value = probe.getPropertyValue(property);
      if (!value) throw new Error(`Missing or invalid theme token ${name}`);
      return value;
    }
    return {
      background: token('background'),
      foreground: token('foreground'),
      card: token('card'),
      muted: token('muted'),
      mutedForeground: token('muted-foreground'),
      border: token('border'),
      input: token('input'),
      destructive: token('destructive'),
      ring: token('ring'),
      radius: token('radius'),
      primary: token('primary', 'action'),
      primaryHover: token('lb-primary-hover', 'action-hover'),
      accent: token('accent'),
      link: token('lb-link', 'link'),
      buttonRadius: token('lb-radius-button', 'radius-md'),
      cardRadius: token('lb-radius-card', 'radius-card'),
    };
  }
  for (const theme of ['light', 'dark']) {
    if (theme === 'dark') {
      await page.getByRole('button', { name: /admin@example.com/ }).click();
      await page
        .getByRole('menu')
        .locator('button:has(svg.lucide-sun)')
        .click();
      await page.keyboard.press('Escape');
    }
    await expect(root).toHaveAttribute('data-theme', theme);
    const host = await page.locator('html').evaluate(themeTokens, false);
    expect(await root.evaluate(themeTokens, true)).toEqual(host);
    await expect(frame.locator('body')).toHaveCSS(
      'background-color',
      await page
        .locator('body')
        .evaluate((el) => getComputedStyle(el).backgroundColor),
    );
  }
  await page.setViewportSize({ width: 360, height: 640 });
  await expect
    .poll(() => iframe.evaluate((el) => el.clientWidth))
    .toBeLessThanOrEqual(360);
  expect(await root.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(
    true,
  );
  const delivery = frame.getByRole('tab', { name: 'Delivery' });
  await delivery.press('ArrowRight');
  await expect(frame.getByRole('tab', { name: 'History' })).toBeFocused();
  await expect(frame.locator('.lb-empty')).toBeVisible();
  await page.keyboard.press('Home');
  await expect(delivery).toHaveAttribute('aria-selected', 'true');
  await page.keyboard.press('Tab');
  await expect(frame.getByRole('textbox')).toHaveCSS('outline-style', 'solid');
  await expect(frame.getByRole('button', { name: 'Cancel' })).toBeDisabled();
  const toggle = frame.getByRole('switch');
  // Layout helpers must respect the browser's native visibility semantics.
  const switchInput = frame.locator('.lb-switch');
  await switchInput.evaluate((el) => el.setAttribute('hidden', ''));
  await expect(switchInput).toBeHidden();
  await switchInput.evaluate((el) => el.removeAttribute('hidden'));
  await page.emulateMedia({ forcedColors: 'active' });
  await expect(toggle).toHaveCSS('appearance', 'auto');
  await page.emulateMedia({ forcedColors: 'none' });
  await expect(toggle).toHaveCSS('appearance', 'none');
  await frame.locator('dialog').evaluate((el) => el.classList.add('lb-stack'));
  await expect(frame.locator('dialog')).toBeHidden();
  await toggle.press('Space');
  await expect(toggle).not.toBeChecked();
  const save = frame.getByRole('button', { name: 'Save changes' });
  await save.click();
  const dialog = frame.getByRole('dialog');
  await expect(dialog).toBeVisible();
  expect(await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(
    true,
  );
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await save.click();
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(frame.getByRole('status')).toHaveText('Saved');
  await expect(frame.locator('.lb-badge')).toHaveText('Paused');
});

for (const pendingAsset of [false, true]) {
  test(`Workspace switch discards ${pendingAsset ? 'late' : 'loaded'} plugin assets`, async ({
    page,
  }) => {
    await installLangBotApiMocks(page, {
      authenticated: true,
      workspaces: [
        makeWorkspaceEntry('workspace-alpha', 'Alpha Workspace'),
        makeWorkspaceEntry('workspace-beta', 'Beta Workspace'),
      ],
    });
    await page.route('**/api/v1/plugins', async (route) => {
      const scope = route.request().headers()['x-workspace-id'];
      expect(['workspace-alpha', 'workspace-beta']).toContain(scope);
      const label = scope === 'workspace-alpha' ? 'Alpha page' : 'Beta page';
      await route.fulfill({
        json: {
          code: 0,
          data: {
            plugins: [
              {
                install_source: 'marketplace',
                install_info: {},
                debug: false,
                manifest: {
                  manifest: {
                    metadata: {
                      author: 'qa',
                      name: 'scoped-page',
                      version: '1.0.0',
                      label: { en_US: label },
                    },
                    spec: {
                      pages: [
                        {
                          id: 'overview',
                          path: 'overview.html',
                          label: { en_US: label },
                        },
                      ],
                    },
                  },
                },
              },
            ],
          },
        },
      });
    });
    const assetHeaders: Record<string, string>[] = [];
    let releaseAsset = () => {};
    const assetGate = new Promise<void>((resolve) => {
      releaseAsset = resolve;
    });
    let assetSettled = () => {};
    const assetFinished = new Promise<void>((resolve) => {
      assetSettled = resolve;
    });
    await page.route(
      '**/api/v1/plugins/qa/scoped-page/authenticated-assets/overview.html',
      async (route) => {
        const headers = route.request().headers();
        assetHeaders.push(headers);
        expect(['workspace-alpha', 'workspace-beta']).toContain(
          headers['x-workspace-id'],
        );
        if (pendingAsset && headers['x-workspace-id'] === 'workspace-alpha') {
          await assetGate;
        }
        const label =
          headers['x-workspace-id'] === 'workspace-alpha' ? 'Alpha' : 'Beta';
        await route.fulfill({
          contentType: 'text/html',
          body: `<!doctype html><html><body><h1>${label} private page</h1></body></html>`,
        });
        if (headers['x-workspace-id'] === 'workspace-alpha') assetSettled();
      },
    );

    try {
      await page.goto('/home/plugin-pages?id=qa%2Fscoped-page%2Foverview');
      await page.getByRole('button', { name: /Alpha Workspace/ }).click();
      await expect(
        page.getByRole('button', { name: 'Alpha page', exact: true }),
      ).toBeVisible();
      await expect.poll(() => assetHeaders.length).toBeGreaterThan(0);
      let previousAssetUrl: string | null = null;
      if (!pendingAsset) {
        await expect(
          page.frameLocator('iframe').getByRole('heading', {
            name: 'Alpha private page',
          }),
        ).toBeVisible();
        previousAssetUrl = await page.locator('iframe').getAttribute('src');
      }
      expect(assetHeaders[0]['x-workspace-id']).toBe('workspace-alpha');
      expect(assetHeaders[0].authorization).toBe('Bearer playwright-token');

      await page.getByRole('button', { name: 'Switch Workspace' }).click();
      await page.getByRole('menuitem', { name: /Beta Workspace/ }).click();
      const switcher = page.getByRole('button', { name: 'Switch Workspace' });
      await expect(page).toHaveURL('/home/bots');
      await expect(switcher).toContainText('Beta Workspace');
      await expect(
        page.getByRole('button', { name: 'Beta page', exact: true }),
      ).toBeVisible();
      await expect(
        page.getByRole('button', { name: 'Alpha page', exact: true }),
      ).toHaveCount(0);
      await expect(page.locator('iframe')).toHaveCount(0);
      if (previousAssetUrl) {
        expect(
          await page.evaluate(async (url) => {
            try {
              await fetch(url);
              return true;
            } catch {
              return false;
            }
          }, previousAssetUrl),
        ).toBe(false);
      }

      const assetsBeforeBeta = assetHeaders.length;
      await page
        .getByRole('button', { name: 'Beta page', exact: true })
        .click();
      await expect
        .poll(() => assetHeaders.length)
        .toBeGreaterThan(assetsBeforeBeta);
      expect(assetHeaders.at(-1)?.['x-workspace-id']).toBe('workspace-beta');
      expect(assetHeaders.at(-1)?.authorization).toBe(
        'Bearer playwright-token',
      );
      const pluginFrame = page.frameLocator('iframe');
      await expect(
        pluginFrame.getByRole('heading', { name: 'Beta private page' }),
      ).toBeVisible();
      releaseAsset();
      await assetFinished;
      await expect(
        pluginFrame.getByRole('heading', { name: 'Beta private page' }),
      ).toBeVisible();
      await expect(
        pluginFrame.getByRole('heading', { name: 'Alpha private page' }),
      ).toHaveCount(0);
    } finally {
      releaseAsset();
    }
  });
}
test('plugin asset hook replaces and revokes URLs on a same-document Workspace change', async ({
  page,
}) => {
  const first = makeWorkspaceEntry('asset-first', 'First', 'local');
  const second = makeWorkspaceEntry('asset-second', 'Second', 'local');
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [first],
  });
  const headers: Array<Record<string, string>> = [];
  await page.route(
    '**/api/v1/plugins/test/asset/authenticated-assets/page.html',
    async (route) => {
      headers.push(route.request().headers());
      await route.fulfill({
        contentType: 'text/html',
        body: `<h1>${headers.at(-1)?.['x-workspace-id']}</h1>`,
      });
    },
  );
  await page.goto('/home/bots');
  const snapshotUuid = () =>
    page.evaluate(async () => {
      const path = '/src/app/infra/http/currentWorkspaceStore.ts';
      return (await import(path)).getCurrentWorkspaceSnapshot()?.workspace.uuid;
    });
  await expect.poll(snapshotUuid).toBe('asset-first');
  // The page still runs `initializeWorkspaceInfo`, which writes the server's
  // Workspace over whatever the selector holds. Switching before it settles
  // gets overwritten back to the old id, so let it land first.
  await page.waitForTimeout(500);
  await expect.poll(snapshotUuid).toBe('asset-first');
  await page.evaluate(async () => {
    const resources = performance
      .getEntriesByType('resource')
      .map((entry) => entry.name);
    const reactPath = resources.find((url) =>
      new URL(url).pathname.endsWith('/react.js'),
    )!;
    const domPath = resources.find((url) =>
      new URL(url).pathname.endsWith('/react-dom_client.js'),
    )!;
    const React = (await import(reactPath)).default;
    const domModule = await import(domPath);
    const { createRoot } = domModule.default || domModule;
    const hookPath = '/src/hooks/useAuthenticatedPluginResource.ts';
    const { useAuthenticatedPluginAsset } = await import(hookPath);
    const host = document.createElement('main');
    host.id = 'asset-hook';
    document.getElementById('root')!.style.display = 'none';
    document.body.appendChild(host);
    const revoke = URL.revokeObjectURL.bind(URL);
    URL.revokeObjectURL = (url) => {
      host.dataset.revoked = JSON.stringify([
        ...JSON.parse(host.dataset.revoked || '[]'),
        url,
      ]);
      revoke(url);
    };
    function Resource() {
      const resource = useAuthenticatedPluginAsset(
        'test',
        'asset',
        'page.html',
      );
      return React.createElement(
        'output',
        { 'data-testid': 'asset-url' },
        resource.url,
      );
    }
    function Harness() {
      const [mounted, setMounted] = React.useState(true);
      return React.createElement(
        React.Fragment,
        null,
        mounted && React.createElement(Resource),
        React.createElement(
          'button',
          { onClick: () => setMounted(false) },
          'Unmount resource',
        ),
      );
    }
    createRoot(host).render(React.createElement(Harness));
  });
  const output = page.getByTestId('asset-url');
  await expect(output).toHaveText(/^blob:/);
  const oldURL = await output.textContent();
  await page.evaluate(async (workspace) => {
    const contextPath = '/src/app/infra/http/workspaceContext.ts';
    const storePath = '/src/app/infra/http/currentWorkspaceStore.ts';
    const context = await import(contextPath);
    const store = await import(storePath);
    context.setActiveWorkspaceUuid(workspace.workspace.uuid);
    store.setCurrentWorkspaceSnapshot(workspace);
  }, second);
  await expect(output).toHaveText(/^blob:/);
  await expect(output).not.toHaveText(oldURL!);
  await expect
    .poll(() => headers.map((item) => item['x-workspace-id']))
    .toEqual(['asset-first', 'asset-second']);
  expect(
    headers.every((item) => item.authorization === 'Bearer playwright-token'),
  ).toBe(true);
  const newURL = await output.textContent();
  await expect
    .poll(() => page.locator('#asset-hook').getAttribute('data-revoked'))
    .toBe(JSON.stringify([oldURL]));
  await page.getByRole('button', { name: 'Unmount resource' }).click();
  await expect(output).toHaveCount(0);
  await expect
    .poll(() => page.locator('#asset-hook').getAttribute('data-revoked'))
    .toBe(JSON.stringify([oldURL, newURL]));
});
