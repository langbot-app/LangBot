import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

const basePath = '**/api/v1/knowledge/bases/library';
const files = [
  {
    uuid: 'guide',
    file_name: 'Handbook.md',
    artifact_id: 'art-guide',
    created_at: '2026-12-03',
  },
  {
    uuid: 'timetable',
    file_name: 'Timetable.pdf',
    artifact_id: 'art-pdf',
    created_at: '2026-12-02',
  },
  { uuid: 'old', file_name: 'Old.md', created_at: '2025-01-01' },
  {
    uuid: 'html',
    file_name: 'Notes.html',
    artifact_id: 'art-html',
    created_at: '2026-01-01',
  },
  {
    uuid: 'missing',
    file_name: 'Missing.md',
    artifact_id: 'art-missing',
    created_at: '2025-01-01',
  },
  {
    uuid: 'private',
    file_name: 'Private.md',
    artifact_id: 'art-private',
    created_at: '2025-01-01',
  },
];
async function library(
  page: Page,
  viewer = false,
  mode = 'full_text',
  capabilities = ['doc_ingestion', 'doc_parsing'],
) {
  const ws = makeWorkspaceEntry('library-workspace', 'Library', 'local');
  if (viewer) {
    ws.membership.role = 'viewer';
    ws.permissions = ['workspace.view', 'resource.view'];
  }
  await installLangBotApiMocks(page, { authenticated: true, workspaces: [ws] });
  const engine = {
    plugin_id: 'langbot-team/LangRAG',
    name: { en_US: 'LangRAG' },
    capabilities,
    creation_schema: [],
    retrieval_schema: [],
  };
  const base = {
    uuid: 'library',
    name: 'Transit',
    initialized: true,
    retrieval_mode: mode,
    knowledge_engine_plugin_id: engine.plugin_id,
    knowledge_engine: engine,
  };
  await page.route(basePath, (route) =>
    route.fulfill({ json: { code: 0, data: { base } } }),
  );
  await page.route(basePath + '/files', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: { files: files.map((f) => ({ ...f, status: 'completed' })) },
      },
    }),
  );
  await page.route(basePath + '/files/*/original', async (route) => {
    const request = route.request();
    expect(request.headers()['x-workspace-id']).toBe('library-workspace');
    expect(request.headers().authorization).toBeTruthy();
    const id = request.url().split('/').at(-2);
    if (id === 'missing' || id === 'private')
      return route.fulfill({ status: id === 'missing' ? 410 : 403 });
    if (id === 'timetable')
      return route.fulfill({
        contentType: 'application/pdf',
        body: '%PDF-1.4\n%%EOF',
      });
    if (id === 'html')
      return route.fulfill({
        contentType: 'text/html',
        body: '<p>HTML file contents</p>',
      });
    await route.fulfill({
      contentType: 'text/markdown;charset=utf-8',
      body: '# Departure guide\n\nLeaves at **22:35**. [Timetable](Timetable.pdf)',
    });
  });
}

async function expectReadingActionsHidden(page: Page) {
  const download = page
    .getByRole('link', { name: 'Download', exact: true })
    .or(page.getByRole('button', { name: 'Download', exact: true }));
  await expect(download).toHaveCount(0);
  await expect(
    page.getByRole('button', {
      name: /^(Indexed passages|Document excerpts)$/,
    }),
  ).toHaveCount(0);
}

for (const mode of ['full_text', 'legacy']) {
  test(`an interrupted upload explains recovery in ${mode} libraries`, async ({
    page,
  }) => {
    await library(page, false, mode);
    const files = [
      { uuid: 'interrupted-file', file_name: 'Late.md', status: 'interrupted' },
      { uuid: 'failed-file', file_name: 'Broken.md', status: 'failed' },
    ];
    await page.route(basePath + '/files', (route) =>
      route.fulfill({ json: { code: 0, data: { files } } }),
    );
    let deleted = 0;
    await page.route(basePath + '/files/interrupted-file', (route) => {
      expect(route.request().method()).toBe('DELETE');
      deleted++;
      files.shift();
      return route.fulfill({ json: { code: 0, data: {} } });
    });
    await page.goto('/home/knowledge?id=library');
    const action = page.getByRole('button', {
      name: 'Remove interrupted entry',
    });
    if (mode === 'legacy') {
      await expect(page.getByText(/Ask an administrator/)).toBeVisible();
      await expect(action).toHaveCount(0);
      await page.getByRole('button', { name: 'Actions for Late.md' }).click();
      await expect(
        page.getByRole('menuitem', { name: 'Delete' }),
      ).toHaveAttribute('aria-disabled', 'true');
      expect(deleted).toBe(0);
      return;
    }
    await expect(
      page.getByText(/Remove this entry before uploading/),
    ).toBeVisible();
    await action.click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText('Late.md');
    await expect(dialog).toContainText(
      /removes the document and its index entries/,
    );
    expect(deleted).toBe(0);
    await dialog.getByRole('button', { name: /Confirm/ }).click();
    await expect(
      page.getByText(/The document could not be processed/),
    ).toBeVisible();
    expect(deleted).toBe(1);
  });
}

test('the reader shows document previews without download or index actions', async ({
  page,
}) => {
  await library(page, true);
  await page.goto('/home/knowledge?id=library');
  await expect(
    page.getByRole('heading', { name: 'Departure guide' }),
  ).toBeVisible();
  await expect(page.locator('.markdown-body strong')).toHaveText('22:35');
  await expectReadingActionsHidden(page);
  await expect(
    page.getByRole('button', { name: 'Upload', exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: 'Delete', exact: true }),
  ).toHaveCount(0);
  await expect(page.getByRole('button', { name: /^Actions for / })).toHaveCount(
    0,
  );
  await page.getByRole('button', { name: 'Timetable', exact: true }).click();
  const pdf = page.locator('iframe[title="Timetable.pdf"]');
  await expect(pdf).toBeVisible();
  await expectReadingActionsHidden(page);
  const pdfUrl = (await pdf.getAttribute('src'))!;
  expect(
    await page.evaluate(
      async (u) => (await fetch(u)).blob().then((b) => b.type),
      pdfUrl,
    ),
  ).toBe('application/pdf');
  await page.getByRole('button', { name: 'Notes.html', exact: true }).click();
  await expect(
    page.getByText('Preview is unavailable for this file.', { exact: true }),
  ).toBeVisible();
  await expectReadingActionsHidden(page);
  await expect(pdf).toHaveCount(0);
  expect(
    await page.evaluate(
      async (u) =>
        fetch(u).then(
          () => true,
          () => false,
        ),
      pdfUrl,
    ),
  ).toBe(false);
  await expect(page.getByText('HTML file contents')).toHaveCount(0);
  await page.getByRole('button', { name: 'Knowledge base settings' }).click();
  const settings = page.getByRole('dialog', {
    name: 'Knowledge base settings',
  });
  await expect(settings.locator('input[name="name"]')).toBeDisabled();
  await expect(settings.locator('input[name="description"]')).toBeDisabled();
  await expect(settings.getByRole('button', { name: 'Icon' })).toBeDisabled();
  await expect(
    settings.getByRole('switch', { name: 'Keep original uploads' }),
  ).toBeDisabled();
  await expect(settings.getByRole('button', { name: 'Save' })).toHaveCount(0);
  await expect(settings.getByRole('button', { name: /^Delete/ })).toHaveCount(
    0,
  );
});

test('document images share a scoped request, fit both viewports and open at actual size', async ({
  page,
}) => {
  await library(page, true);
  const [wide, tall] = await page.evaluate(() =>
    [
      [4096, 128],
      [128, 4096],
    ].map(([width, height]) => {
      const canvas = document.createElement('canvas');
      canvas.width = width;
      canvas.height = height;
      canvas.getContext('2d')!.fillRect(0, 0, width, height);
      return canvas.toDataURL().split(',')[1];
    }),
  );
  const first = 'art_' + '1'.repeat(32);
  const second = 'art_' + '2'.repeat(32);
  const tooWide = Buffer.from(wide, 'base64');
  tooWide.writeUInt32BE(32769, 16);
  const fetched: string[] = [];
  const external = 'https://pictures.example.invalid';
  const remote: string[] = [];
  await page.route(external + '/**', (route) => {
    const request = route.request();
    remote.push(new URL(request.url()).pathname);
    for (const key of ['authorization', 'referer', 'x-workspace-id'])
      expect(request.headers()[key]).toBeUndefined();
    return route.fulfill({
      contentType: 'image/png',
      headers: { 'Access-Control-Allow-Origin': '*' },
      body: Buffer.from(wide, 'base64'),
    });
  });
  await page.route(basePath + '/images/**', (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const id = url.pathname.split('/').at(-1)!;
    expect(request.headers()['x-workspace-id']).toBe('library-workspace');
    expect(request.headers().authorization).toBeTruthy();
    expect(url.searchParams.get('file_id')).toBe('guide');
    fetched.push(id);
    return route.fulfill({
      contentType: 'image/png',
      body: Buffer.from(id === first ? wide : tall, 'base64'),
    });
  });
  await page.route(basePath + '/files/guide/original', (route) =>
    route.fulfill({
      contentType: 'text/markdown',
      body: [
        '![Panorama](kb-image:' + first + ')',
        '![Map](kb-image:' + second + ')',
        '![Map copy](kb-image:' + second + ')',
        '![Legacy embedded](data:image/png;base64,' + wide + ')',
        '![Legacy untrusted](data:image/png;base64,' +
          tooWide.toString('base64') +
          ')',
        '![Missing](missing.png)',
        '![Outside](' + external + '/outside.png)',
        '<img src="' + external + '/hidden.png">',
      ].join('\n\n'),
    }),
  );
  await page.goto('/home/knowledge?id=library');
  const article = page.locator('article[data-kb-scroll]');
  const image = article.getByRole('img', { name: 'Panorama', exact: true });
  await expect(image).toBeVisible();
  const url = (await image.getAttribute('src'))!;
  expect(url).toMatch(/^blob:/);
  await article.getByRole('img', { name: 'Map copy' }).scrollIntoViewIfNeeded();
  await article
    .getByRole('img', { name: 'Legacy embedded' })
    .scrollIntoViewIfNeeded();
  await expect(article).not.toContainText('data:image/png;base64');
  await expect(
    article.getByText(/Image unavailable.*Legacy untrusted/),
  ).toBeVisible();
  expect(fetched.sort()).toEqual([first, second]);
  await expect(article.getByText(/Image unavailable.*Missing/)).toBeVisible();
  expect(remote).toEqual([]);
  for (const width of [1430, 390]) {
    await page.setViewportSize({ width, height: 844 });
    expect(
      await article.evaluate((el) => el.scrollWidth - el.clientWidth),
    ).toBeLessThanOrEqual(1);
    expect((await image.boundingBox())!.width).toBeLessThanOrEqual(
      Math.min(width, 720),
    );
    expect(
      (await article
        .getByRole('img', { name: 'Map', exact: true })
        .boundingBox())!.height,
    ).toBeLessThanOrEqual(480);
  }
  const zoom = article.getByRole('button', { name: 'Enlarge Panorama' });
  const map = article.getByRole('button', { name: 'Enlarge Map', exact: true });
  expect((await zoom.boundingBox())!.height).toBeGreaterThanOrEqual(40);
  expect((await map.boundingBox())!.width).toBeGreaterThanOrEqual(40);
  await map.click();
  const mapDialog = page.getByRole('dialog', { name: 'Map', exact: true });
  await expect(mapDialog).toBeVisible();
  const mapPreview = mapDialog.getByRole('img');
  await expect
    .poll(() => mapPreview.evaluate((el) => el.clientHeight))
    .toBe(4096);
  expect(
    await mapPreview.evaluate((el) => {
      const viewport = el.closest('button')!.parentElement!;
      viewport.scrollTop = viewport.scrollHeight;
      return viewport.scrollTop;
    }),
  ).toBeGreaterThan(3000);
  await page.keyboard.press('Escape');
  await expect(map).toBeFocused();
  await zoom.click();
  const dialog = page.getByRole('dialog', { name: 'Panorama' });
  await expect(dialog).toBeVisible();
  await dialog.getByRole('button', { name: 'Show actual size' }).click();
  expect((await dialog.getByRole('img').boundingBox())!.width).toBe(4096);
  await page.keyboard.press('Escape');
  await expect(zoom).toBeFocused();
  await page.setViewportSize({ width: 1430, height: 890 });
  await article.getByRole('button', { name: /Load external image/ }).click();
  await expect(article.getByRole('img', { name: 'Outside' })).toBeVisible();
  expect(remote).toEqual(['/outside.png']);
  await page
    .getByRole('button', { name: 'Timetable.pdf', exact: true })
    .click();
  await expect(image).toHaveCount(0);
  await expect
    .poll(() =>
      page.evaluate(
        async (src) =>
          fetch(src).then(
            () => true,
            () => false,
          ),
        url,
      ),
    )
    .toBe(false);
});

test('document menus rename and delete the chosen row without switching the reader', async ({
  page,
}) => {
  await library(page);
  let displayName: string | null = null;
  let deleted = false;
  const mutations: string[] = [];
  await page.route(basePath + '/files', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          files: files
            .filter((file) => !deleted || file.uuid !== 'timetable')
            .map((file) => ({
              ...file,
              display_name: file.uuid === 'timetable' ? displayName : null,
              status: 'completed',
            })),
        },
      },
    }),
  );
  await page.route(basePath + '/files/timetable', (route) => {
    const request = route.request();
    expect(request.headers()['x-workspace-id']).toBe('library-workspace');
    mutations.push(request.method());
    if (request.method() === 'PATCH') {
      expect(request.postDataJSON()).toEqual({ file_name: 'Departures.pdf' });
      displayName = 'Departures.pdf';
      return route.fulfill({
        json: { code: 0, data: { display_name: displayName } },
      });
    }
    expect(request.method()).toBe('DELETE');
    deleted = true;
    return route.fulfill({ json: { code: 0, data: {} } });
  });
  await page.goto('/home/knowledge?id=library');
  const rail = page.getByRole('navigation', { name: 'Documents' });
  const original = page.getByRole('heading', { name: 'Departure guide' });
  await expect(original).toBeVisible();
  await expect(page.getByRole('button', { name: 'Delete File' })).toHaveCount(
    0,
  );

  async function openActions(name: string) {
    await rail.getByRole('button', { name, exact: true }).hover();
    await rail
      .getByRole('button', { name: 'Actions for ' + name, exact: true })
      .click();
  }
  const rename = page.getByRole('menuitem', { name: 'Rename', exact: true });
  const remove = page.getByRole('menuitem', { name: 'Delete', exact: true });
  const input = rail.getByRole('textbox', { name: 'File Name' });
  await openActions('Timetable.pdf');
  await expect(page.getByRole('menuitem')).toHaveCount(2);
  await expect(remove).toBeVisible();
  await rename.click();
  await expect(input).toBeFocused();
  await input.fill('Cancel.pdf');
  await input.press('Escape');
  expect(mutations).toEqual([]);

  await openActions('Timetable.pdf');
  await rename.click();
  await input.fill('Departures.pdf');
  await input.press('Enter');
  await expect(
    rail.getByRole('button', { name: 'Departures.pdf', exact: true }),
  ).toBeVisible();
  await expect(original).toBeVisible();
  expect(mutations).toEqual(['PATCH']);
  await page.getByRole('button', { name: 'Timetable', exact: true }).click();
  await expect(page.locator('iframe[title="Departures.pdf"]')).toBeVisible();
  await rail.getByRole('button', { name: 'Handbook.md', exact: true }).click();

  await openActions('Departures.pdf');
  await remove.click();
  const confirm = page.getByRole('dialog', { name: 'Confirm Delete' });
  await expect(
    confirm.getByText('Departures.pdf', { exact: true }),
  ).toBeVisible();
  await confirm.getByRole('button', { name: 'Cancel' }).click();
  expect(mutations).toEqual(['PATCH']);
  await openActions('Departures.pdf');
  await remove.click();
  await confirm.getByRole('button', { name: 'Confirm Delete' }).click();
  await expect(confirm).toHaveCount(0);
  await expect(
    rail.getByRole('button', { name: 'Departures.pdf', exact: true }),
  ).toHaveCount(0);
  await expect(original).toBeVisible();
  expect(mutations).toEqual(['PATCH', 'DELETE']);
});

test('legacy indexed passages paginate without totals and original access errors stay distinct', async ({
  page,
}) => {
  await library(page);
  let privateChunkReads = 0;
  await page.route(basePath + '/files/*/chunks?**', (route) => {
    const request = route.request();
    expect(request.headers()['x-workspace-id']).toBe('library-workspace');
    if (request.url().includes('/private/')) privateChunkReads++;
    const offset = Number(new URL(request.url()).searchParams.get('offset'));
    const items = Array.from({ length: offset === 0 ? 20 : 1 }, (_, i) => ({
      id: String(offset + i),
      document: 'Station ' + (offset + i + 1),
    }));
    return route.fulfill({ json: { code: 0, data: { total: -1, items } } });
  });
  await page.goto('/home/knowledge?id=library');
  await expect(
    page.getByRole('heading', { name: 'Departure guide' }),
  ).toBeVisible();
  await expectReadingActionsHidden(page);
  await page.getByRole('button', { name: 'Old.md', exact: true }).click();
  await expect(page.getByText('Station 1', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await expect(page.getByText('Station 21', { exact: true })).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Next', exact: true }),
  ).toHaveCount(0);
  await page.getByRole('button', { name: 'Missing.md', exact: true }).click();
  await expect(page.getByText('Station 1', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Private.md', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Retry' })).toBeVisible();
  await expect(page.getByText('Station 1', { exact: true })).toHaveCount(0);
  expect(privateChunkReads).toBe(0);
});

test('existing settings links open a dialog over the document reader', async ({
  page,
}) => {
  await library(page);
  await page.goto('/home/knowledge?id=library&tab=settings');
  const dialog = page.getByRole('dialog', { name: 'Knowledge base settings' });
  await expect(dialog.locator('input[name="name"]')).toHaveValue('Transit');
  await expect(dialog.getByText(/enables file previews/)).toBeVisible();
  await expect(
    dialog.getByRole('button', { name: 'Delete this knowledge base' }),
  ).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(
    page.getByRole('heading', { name: 'Departure guide' }),
  ).toBeVisible();
});

test('the mobile reader keeps library actions above the document drawer', async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await library(page);
  await page.goto('/home/knowledge?id=library');
  const breadcrumb = page.getByRole('navigation', { name: 'breadcrumb' });
  const header = page.locator('header').filter({ has: breadcrumb });
  await expect(breadcrumb.getByText('Transit')).toBeVisible();
  await expect(
    page.getByRole('separator', { name: 'Resize document list' }),
  ).toBeHidden();
  await page.getByRole('button', { name: 'Documents', exact: true }).click();
  const directory = page.getByRole('dialog', { name: 'Documents' });
  await expect(directory.locator('aside h2')).toHaveText(
    `Documents${files.length}`,
  );
  await expect(
    directory.getByRole('button', { name: /^Delete( this knowledge base)?$/ }),
  ).toHaveCount(0);
  await expect(
    directory.getByRole('button', {
      name: /Knowledge base settings|Retrieve Test/,
    }),
  ).toHaveCount(0);
  await directory
    .getByRole('button', { name: 'Handbook.md', exact: true })
    .click();
  await expect(directory).toHaveCount(0);
  for (const name of ['Knowledge base settings', 'Retrieve Test']) {
    await header.getByRole('button', { name, exact: true }).click();
    const panel = page.getByRole('dialog', { name, exact: true });
    await expect(panel).toBeVisible();
    await expect(page.locator('[data-slot="sheet-content"]')).toHaveCount(0);
    await panel.getByRole('button', { name: 'Close', exact: true }).click();
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect(
      page.getByRole('heading', { name: 'Departure guide' }),
    ).toBeVisible();
  }
});

test('resizing the document list preserves the reader and remembers its width', async ({
  page,
}) => {
  await library(page);
  await page.goto('/home/knowledge?id=library');
  const panel = page.locator('[data-knowledge-reader]');
  const divider = panel.getByRole('separator', {
    name: 'Resize document list',
  });
  const listWidth = async () =>
    (await panel.locator('aside').boundingBox())!.width;
  const heading = panel.getByRole('heading', { name: 'Departure guide' });
  await expect(heading).toHaveCSS('font-size', '24px');
  await expect(panel.locator('article p').first()).toHaveCSS(
    'font-size',
    '15px',
  );
  const original = (await panel.locator('article').elementHandle())!;
  await expect(divider).toHaveAttribute('aria-orientation', 'vertical');
  await expect(divider).toHaveAttribute('aria-valuenow', '240');
  const initial = await listWidth();
  async function dragBy(dx: number) {
    const { x, y, width, height } = (await divider.boundingBox())!;
    await page.mouse.move(x + width / 2, y + height / 2);
    await page.mouse.down();
    await page.mouse.move(x + width / 2 + dx, y + height / 2, { steps: 5 });
    await page.mouse.up();
  }
  await dragBy(80);
  await expect.poll(listWidth).toBe(initial + 80);
  await dragBy(-40);
  await expect.poll(listWidth).toBe(initial + 40);
  expect(await original.evaluate((node) => node.isConnected)).toBe(true);
  // Persistence runs after pointer capture is released.
  await expect
    .poll(() =>
      page.evaluate(() =>
        localStorage.getItem('langbot-knowledge-directory-width'),
      ),
    )
    .toBe('280');
  await page.reload();
  await expect(divider).toHaveAttribute('aria-valuenow', '280');
  await divider.press('ArrowRight');
  await expect.poll(listWidth).toBeGreaterThan(initial + 40);
  await divider.press('ArrowLeft');
  await expect(divider).toHaveAttribute('aria-valuenow', '280');
  await divider.press('Home');
  await expect.poll(listWidth).toBeLessThan(initial);
  await divider.press('End');
  await expect.poll(listWidth).toBeGreaterThan(initial + 80);
  await divider.dblclick();
  await expect(divider).toHaveAttribute('aria-valuenow', '240');
  await expect.poll(listWidth).toBe(initial);
});

test('library dialogs preserve the reading position on close, outside click and Escape', async ({
  page,
}) => {
  await library(page);
  await page.route(basePath + '/files/guide/original', (route) =>
    route.fulfill({
      contentType: 'text/markdown',
      body:
        '# Departure guide\n\n' +
        Array.from({ length: 120 }, (_, i) => 'Stop ' + i).join('\n\n'),
    }),
  );
  await page.goto('/home/knowledge?id=library&tab=documents');
  const heading = page.getByRole('heading', { name: 'Departure guide' });
  await expect(heading).toBeVisible();
  const breadcrumb = page.getByRole('navigation', { name: 'breadcrumb' });
  await expect(breadcrumb).toHaveCount(1);
  await expect(
    breadcrumb.getByRole('link', { name: 'Home', exact: true }),
  ).toBeVisible();
  await expect(
    breadcrumb.getByRole('link', { name: 'Knowledge', exact: true }),
  ).toHaveAttribute('href', '/home/knowledge');
  await expect(breadcrumb.locator('[aria-current="page"]')).toHaveText(
    'Transit',
  );
  await expect(
    breadcrumb.getByText('Handbook.md', { exact: true }),
  ).toHaveCount(0);
  const panel = page.locator('[data-knowledge-reader]');
  const header = page.locator('header').filter({ has: breadcrumb });
  const documentHeader = panel.locator('header');
  const filename = documentHeader.getByText('Handbook.md', { exact: true });
  await expect(filename).toBeVisible();
  await expect(
    documentHeader.getByRole('button', { name: 'Version history' }),
  ).toBeVisible();
  await expect(
    documentHeader.getByRole('button', {
      name: /Knowledge base settings|Retrieve Test/,
    }),
  ).toHaveCount(0);
  await expect(panel.getByText('Transit', { exact: true })).toHaveCount(0);
  await expect(panel.locator('aside h2')).toHaveText(
    `Documents${files.length}`,
  );
  await expect(
    page.getByRole('heading', { name: /Transit/, level: 1 }),
  ).toHaveCount(0);
  await expect(
    page.getByRole('tab', { name: /^(Documents|Configuration)$/ }),
  ).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: /^Delete( this knowledge base)?$/ }),
  ).toHaveCount(0);
  const settings = header.getByRole('button', {
    name: 'Knowledge base settings',
    exact: true,
  });
  const retrieve = header.getByRole('button', {
    name: 'Retrieve Test',
    exact: true,
  });
  const nameBox = (await filename.boundingBox())!;
  const crumbBox = (await breadcrumb.boundingBox())!;
  expect(nameBox.y).toBeGreaterThan(crumbBox.y + crumbBox.height);
  for (const action of [settings, retrieve]) {
    await expect(action.locator('svg')).toBeVisible();
    await expect(action).toHaveText('');
    const box = (await action.boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(crumbBox.x + crumbBox.width);
    const middle = crumbBox.y + crumbBox.height / 2;
    expect(middle).toBeGreaterThanOrEqual(box.y);
    expect(middle).toBeLessThanOrEqual(box.y + box.height);
  }
  const editInfo = page.getByRole('button', {
    name: 'Edit basic information',
    exact: true,
  });
  await expect(editInfo).toHaveCount(0);
  const reader = page.locator('article').filter({ has: heading });
  const original = (await reader.elementHandle())!;
  const scroll = await original.evaluate((element) => {
    element.scrollTop = 400;
    return element.scrollTop;
  });
  expect(scroll).toBeGreaterThan(0);

  for (const action of [settings, retrieve]) {
    for (const dismiss of ['close', 'outside', 'escape']) {
      await action.click();
      const dialog = page.getByRole('dialog', {
        name: action === settings ? 'Knowledge base settings' : 'Retrieve Test',
      });
      await expect(dialog).toBeVisible();
      const close = dialog.getByRole('button', { name: 'Close', exact: true });
      await expect(close).toBeFocused();
      if (dismiss === 'close') {
        const box = (await dialog.boundingBox())!;
        const viewport = page.viewportSize()!;
        expect(
          Math.abs(box.x + box.width / 2 - viewport.width / 2),
        ).toBeLessThan(3);
        expect(
          Math.abs(box.y + box.height / 2 - viewport.height / 2),
        ).toBeLessThan(3);
      }
      if (dismiss === 'close' && action === settings) {
        await expect(editInfo).toHaveCount(0);
        await expect(dialog.locator('input[name="name"]')).toBeVisible();
        await expect(dialog.locator('input[name="description"]')).toBeVisible();
      }
      if (dismiss === 'close') await close.click();
      if (dismiss === 'outside')
        await page
          .locator('[data-slot="dialog-overlay"]')
          .click({ position: { x: 4, y: 4 } });
      if (dismiss === 'escape') await page.keyboard.press('Escape');
      await expect(dialog).toHaveCount(0);
      await expect(
        page.getByRole('button', { name: 'Handbook.md', exact: true }),
      ).toHaveAttribute('aria-current', 'true');
      expect(
        await original.evaluate((element) => [
          element.isConnected,
          element.scrollTop,
        ]),
      ).toEqual([true, scroll]);
    }
  }
});

test('full-text hits open the source PDF at the reported page and omit vector distance', async ({
  page,
}) => {
  await library(page);
  let sourcePage: unknown = 2;
  await page.route(basePath + '/retrieve', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          results: [
            {
              id: 'hit',
              metadata: { file_id: 'timetable', page: sourcePage },
              content: [{ type: 'text', text: '**Train 73**' }],
              distance: 0,
            },
          ],
        },
      },
    }),
  );
  await page.goto('/home/knowledge?id=library');
  await expect(
    page.getByRole('heading', { name: 'Departure guide' }),
  ).toBeVisible();
  const retrieve = page.getByRole('button', {
    name: 'Retrieve Test',
    exact: true,
  });
  const dialog = page.getByRole('dialog', { name: 'Retrieve Test' });
  await retrieve.click();
  await dialog.getByPlaceholder('Enter query text...').fill('train');
  await dialog.getByRole('button', { name: 'Query', exact: true }).click();
  await expect(dialog.locator('.markdown-body strong')).toHaveText('Train 73');
  await expect(page.getByText(/Distance:\s*0/)).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Timetable.pdf' }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.locator('iframe[title="Timetable.pdf"]')).toHaveAttribute(
    'src',
    /#page=2$/,
  );
  const pdf = page.locator('iframe[title="Timetable.pdf"]');
  const sourceUrl = (await pdf.getAttribute('src'))!;
  await page.getByRole('button', { name: 'Knowledge base settings' }).click();
  const settings = page.getByRole('dialog', {
    name: 'Knowledge base settings',
  });
  await expect(settings.locator('input[name="name"]')).toHaveValue('Transit');
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(pdf).toHaveAttribute('src', sourceUrl);
  sourcePage = 'unknown';
  await page.getByRole('button', { name: 'Retrieve Test' }).click();
  await dialog.getByPlaceholder('Enter query text...').fill('again');
  await dialog.getByRole('button', { name: 'Query', exact: true }).click();
  await dialog.getByRole('button', { name: 'Timetable.pdf' }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.locator('iframe[title="Timetable.pdf"]')).toHaveAttribute(
    'src',
    /^blob:[^#]+$/,
  );
});

test('a PDF citation opens the parsed passage when no original was retained', async ({
  page,
}) => {
  await library(page);
  const file = {
    ...files[1],
    artifact_id: null,
    status: 'completed',
    document_version: 1,
  };
  const text = 'The airport train leaves at 22:35.';
  await page.route(basePath + '/files', (route) =>
    route.fulfill({ json: { code: 0, data: { files: [file] } } }),
  );
  await page.route(basePath + '/files/timetable/document', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          file_id: file.uuid,
          version: 1,
          markdown: '# Timetable\n\n' + 'Schedule\n\n'.repeat(200) + text,
        },
      },
    }),
  );
  const hit = {
    id: 'hit',
    metadata: { file_id: file.uuid, page: 3 },
    content: [{ type: 'text', text }],
  };
  await page.route(basePath + '/retrieve', (route) =>
    route.fulfill({ json: { code: 0, data: { results: [hit] } } }),
  );
  await page.goto('/home/knowledge?id=library');
  await expect(page.getByRole('heading', { name: 'Timetable' })).toBeVisible();
  await page.getByRole('button', { name: 'Retrieve Test' }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByPlaceholder('Enter query text...').fill('airport');
  await dialog.getByRole('button', { name: 'Query', exact: true }).click();
  await dialog.getByRole('button', { name: 'Timetable.pdf' }).click();
  await expect(page.locator('article').getByText(text)).toBeInViewport();
  await expect(page.getByRole('button', { name: 'Original file' })).toHaveCount(
    0,
  );
  await expect(page.locator('iframe[title="Timetable.pdf"]')).toHaveCount(0);
});

test('hits without page metadata open the matching passage and keep its position on return', async ({
  page,
}) => {
  await library(page);
  const finalLine = 'Last ferry leaves at 23:06.';
  const markdown = '# Port guide\n\n' + 'Schedule\n\n'.repeat(300) + finalLine;
  await page.route(basePath + '/files', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          files: files.slice(0, 2).map((f, i) => ({
            ...f,
            status: 'completed',
            document_version: i,
          })),
        },
      },
    }),
  );
  await page.route(basePath + '/files/timetable/document', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          version: 1,
          file_id: 'timetable',
          markdown,
          created_at: '2026-12-12T10:00:00',
        },
      },
    }),
  );
  await page.route(basePath + '/retrieve', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          results: [
            {
              id: 'hit',
              metadata: { file_id: 'timetable' },
              content: [{ type: 'text', text: 'Schedule\n\n' + finalLine }],
            },
          ],
        },
      },
    }),
  );
  await page.goto('/home/knowledge?id=library');
  const query = page.getByRole('button', { name: 'Retrieve Test' });
  await query.click();
  const dialog = page.getByRole('dialog');
  await dialog.getByPlaceholder('Enter query text...').fill('Last ferry');
  await dialog.getByRole('button', { name: 'Query', exact: true }).click();
  await dialog.getByRole('button', { name: 'Timetable.pdf' }).click();
  const match = page.locator('article').getByText(finalLine, { exact: true });
  await expect(match).toBeInViewport();
  await page.getByRole('button', { name: 'Handbook.md', exact: true }).click();
  await page
    .getByRole('button', { name: 'Timetable.pdf', exact: true })
    .click();
  await expect(page.locator('iframe[title="Timetable.pdf"]')).toBeVisible();
  await page.getByRole('button', { name: 'Parsed text' }).click();
  await expect(match).toBeInViewport();
  const article = page.locator('article[data-kb-scroll]');
  await article.evaluate((el) => {
    el.scrollTop = 0;
  });
  const stamp = article.getByRole('button', { name: /Edited|Just edited/ });
  await stamp.click();
  await expect(
    page.getByRole('dialog', { name: 'Version history' }),
  ).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(stamp).toBeFocused();
});

async function openUpload(page: Page) {
  await page.getByRole('button', { name: 'Upload', exact: true }).click();
  const input = page.locator('#file-upload');
  await expect(input).toBeFocused();
  await expect(
    page.getByRole('combobox', { name: 'Select Parser' }),
  ).toHaveCount(0);
  await expect(parserSettings(page)).toHaveCount(0);
  return input;
}

function parserSettings(page: Page) {
  return page
    .getByRole('dialog', { name: 'Upload', exact: true })
    .getByRole('button', { name: 'Parser settings', exact: true });
}

test('missing LangRAG blocks writes and search before file selection but retains reading and cleanup', async ({
  page,
}) => {
  await library(page, false, 'legacy', []);
  await page.route(basePath + '/files', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          files: [
            { ...files[0], status: 'completed' },
            {
              ...files[0],
              uuid: 'failed',
              file_name: 'Failed.txt',
              status: 'failed',
            },
          ],
        },
      },
    }),
  );
  await page.goto('/home/knowledge?id=library&tab=retrieve');
  const warning = page
    .getByRole('alert')
    .filter({ hasText: 'LangRAG is unavailable' });
  await expect(warning).toBeVisible();
  await expect(
    warning.getByRole('link', { name: 'Extension Market' }),
  ).toHaveAttribute('href', '/home/add-extension');
  await expect(
    page.getByRole('button', { name: 'Upload', exact: true }),
  ).toBeDisabled();
  await expect(
    page.getByRole('button', { name: 'Retrieve Test', exact: true }),
  ).toBeDisabled();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(
    page.getByRole('heading', { name: 'Departure guide' }),
  ).toBeVisible();
  for (const [index, enabled] of [
    [0, false],
    [1, true],
  ] as const) {
    await page
      .locator('nav[aria-label="Documents"] button[aria-haspopup="menu"]')
      .nth(index)
      .click();
    await expect(page.getByRole('menuitem', { name: 'Delete' })).toBeEnabled({
      enabled,
    });
    await page.keyboard.press('Escape');
  }
  await page.getByRole('button', { name: 'Knowledge base settings' }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog.locator('input[name="name"]')).toBeDisabled();
  await expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled();
  await page.keyboard.press('Escape');
  await page.route('**/api/v1/knowledge/engines', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          engines: [
            {
              plugin_id: 'langbot-team/LangRAG',
              name: { en_US: 'LangRAG' },
              capabilities: ['doc_ingestion'],
            },
          ],
        },
      },
    }),
  );
  await warning.getByRole('button', { name: 'Refresh' }).click();
  await expect(warning).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: 'Upload', exact: true }),
  ).toBeEnabled();
});

test('a registered retrieval-only engine with empty capabilities is usable', async ({
  page,
}) => {
  await library(page);
  const engine = {
    plugin_id: 'acme/search',
    name: { en_US: 'Search' },
    capabilities: [],
  };
  await page.route(basePath, (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          base: {
            uuid: 'library',
            name: 'Transit',
            knowledge_engine_plugin_id: engine.plugin_id,
            knowledge_engine: engine,
          },
        },
      },
    }),
  );
  await page.route('**/api/v1/knowledge/engines', (route) =>
    route.fulfill({ json: { code: 0, data: { engines: [engine] } } }),
  );
  await page.goto('/home/knowledge?id=library');
  await expect(page.getByRole('textbox')).toBeEnabled();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await page.route('**/api/v1/knowledge/engines', (route) =>
    route.fulfill({ json: { code: 0, data: { engines: [] } } }),
  );
  await page.reload();
  await expect(page.getByRole('alert')).toContainText('acme/search');
  await expect(page.getByRole('textbox')).toBeDisabled();
});

test('upload checks empty files, PDF headers and DOC support before sending any bytes', async ({
  page,
}) => {
  await library(page);
  let transfers = 0;
  await page.route('**/api/v1/files/documents', (route) => {
    transfers++;
    return route.abort();
  });
  await page.route('**/api/v1/knowledge/parsers**', (route) =>
    route.fulfill({ json: { code: 0, data: { parsers: [] } } }),
  );
  await page.goto('/home/knowledge?id=library');
  const input = await openUpload(page);
  const alert = page.getByRole('dialog').getByRole('alert');
  await input.setInputFiles({
    name: 'empty.txt',
    mimeType: 'text/plain',
    buffer: Buffer.alloc(0),
  });
  await expect(alert).toContainText('This file is empty');
  await input.setInputFiles({
    name: 'broken.PDF',
    mimeType: 'application/pdf',
    buffer: Buffer.from('not a PDF'),
  });
  await expect(alert).toContainText('Missing PDF header');
  await input.setInputFiles({
    name: 'old.doc',
    mimeType: 'application/msword',
    buffer: Buffer.from('legacy'),
  });
  await expect(alert).toContainText('Save the DOC file as DOCX');
  expect(transfers).toBe(0);
  await page.keyboard.press('Escape');
  await expect(
    page.getByRole('button', { name: 'Upload', exact: true }),
  ).toBeFocused();
  await expect(
    page.getByRole('heading', { name: 'Departure guide' }),
  ).toBeVisible();
});

const xlsxType =
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
const xlsxBytes = Buffer.from('504b0304140006000800000021', 'hex');

async function drop(page: Page, name: string, type: string, bytes: Buffer) {
  const data = await page.evaluateHandle(
    ({ name, type, bytes }) => {
      const transfer = new DataTransfer();
      transfer.items.add(new File([new Uint8Array(bytes)], name, { type }));
      return transfer;
    },
    { name, type, bytes: [...bytes] },
  );
  await page
    .locator('label:has(#file-upload)')
    .dispatchEvent('drop', { dataTransfer: data });
}

async function parserRoutes(page: Page, installed: boolean) {
  const added: (string | undefined)[] = [];
  const lookups: (string | null)[] = [];
  const parser = {
    plugin_id: 'acme/Sheets',
    name: { en_US: 'Sheets' },
    supported_mime_types: [xlsxType],
  };
  await page.route('**/api/v1/knowledge/parsers**', (route) => {
    const type = new URL(route.request().url()).searchParams.get('mime_type');
    lookups.push(type);
    const parsers = installed && (!type || type === xlsxType) ? [parser] : [];
    return route.fulfill({ json: { code: 0, data: { parsers } } });
  });
  await page.route('**/api/v1/files/documents', (route) =>
    route.fulfill({ json: { code: 0, data: { file_id: 'upload' } } }),
  );
  await page.route(basePath + '/files', (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    added.push(route.request().postDataJSON().parser_plugin_id);
    return route.fulfill({ json: { code: 0, data: { task_id: 1 } } });
  });
  return { added, lookups };
}

test('binary files LangRAG cannot read are stopped while text still uploads', async ({
  page,
}) => {
  await library(page);
  const { added } = await parserRoutes(page, false);
  await page.goto('/home/knowledge?id=library');
  const input = await openUpload(page);
  const dialog = page.getByRole('dialog', { name: 'Upload', exact: true });
  await expect(input).not.toHaveAttribute('accept');
  for (const [name, type] of [
    ['Budget.xlsx', xlsxType],
    ['Budget.xlsx', ''],
    ['blob', ''],
  ]) {
    await drop(page, name, type, xlsxBytes);
    await expect(dialog.getByRole('alert')).toContainText(
      'No parser supports this file type',
    );
    await expect(
      dialog.getByRole('button', { name: 'Upload', exact: true }),
    ).toHaveCount(0);
    await dialog.getByRole('button', { name: 'Cancel' }).click();
  }
  expect(added).toEqual([]);
  await drop(page, 'prices.csv', '', Buffer.from('item,price\r\ntea,4\r\n'));
  await expect(parserSettings(page)).toHaveAttribute('aria-expanded', 'false');
  await expect(dialog.getByRole('combobox')).toHaveCount(0);
  expect(added).toEqual([]);
  await dialog.getByRole('button', { name: 'Upload', exact: true }).click();
  await expect.poll(() => added.length).toBe(1);
  expect(added[0]).toBeFalsy();
});

test('a single compatible parser is preselected and waits for upload confirmation', async ({
  page,
}) => {
  await library(page);
  const { added, lookups } = await parserRoutes(page, true);
  await page.goto('/home/knowledge?id=library');
  await openUpload(page);
  const dialog = page.getByRole('dialog', { name: 'Upload', exact: true });
  await expect(dialog).toContainText('HTML, ZIP, XLSX · Up to 10 MB');
  // Some systems report no type for a dropped workbook.
  const requests: string[] = [];
  page.on('request', (request) => {
    if (request.url().endsWith('/api/v1/files/documents'))
      requests.push(request.url());
  });
  await drop(page, 'Budget.xlsx', '', xlsxBytes);
  await expect(parserSettings(page)).toHaveAttribute('aria-expanded', 'false');
  await expect(dialog.getByRole('combobox')).toHaveCount(0);
  expect(requests).toHaveLength(0);
  await dialog.getByRole('button', { name: 'Upload', exact: true }).click();
  await expect.poll(() => added).toEqual(['acme/Sheets']);
  expect(requests).toHaveLength(1);
  expect(lookups.at(-1)).toBe(xlsxType);
});

test('upload identifies the failing step and replaces diagnostics on retry', async ({
  page,
  context,
}) => {
  await library(page);
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  let checks = 0;
  await page.route('**/api/v1/knowledge/parsers**', (route) => {
    // The picker lists every parser first; only the file check has a type.
    const isFileCheck = route.request().url().includes('mime_type=');
    if (isFileCheck && ++checks === 1) return route.abort();
    return route.fulfill({ json: { code: 0, data: { parsers: [] } } });
  });
  await page.route('**/api/v1/files/documents', (route) =>
    route.fulfill({ json: { code: 0, data: { file_id: 'upload' } } }),
  );
  let attempts = 0;
  const requestId = '0364c1cc-dd4c-44d7-9b45-d0d561a07e8a';
  await page.route(basePath + '/files', (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    if (++attempts === 1)
      return route.fulfill({
        status: 500,
        headers: { 'X-Request-Id': requestId },
        json: { code: 'internal_error', msg: 'Internal server error' },
      });
    return route.fulfill({
      status: 409,
      json: {
        code: 'knowledge_vector_index_conflict',
        msg: 'Index is changing. Retry later.',
      },
    });
  });
  await page.goto('/home/knowledge?id=library');
  const input = await openUpload(page);
  await input.setInputFiles({
    name: 'Guide.pdf',
    mimeType: 'application/pdf',
    buffer: Buffer.from('%PDF-1.4'),
  });
  const dialog = page.getByRole('dialog', { name: 'Upload', exact: true });
  const alert = dialog.getByRole('alert');
  const retry = dialog.getByRole('button', { name: 'Retry' });
  await expect(alert).toContainText('File check failed');
  await expect(alert).toContainText('Check your network connection');
  await retry.click();
  await dialog.getByRole('button', { name: 'Upload', exact: true }).click();
  await expect(alert).toContainText(
    'Could not add the document to the knowledge base',
  );
  await expect(alert).toContainText('Internal server error');
  await expect(alert).toContainText('internal_error');
  await expect(alert).toContainText(requestId);
  await alert.getByRole('button', { name: 'Copy Request ID' }).click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(
    requestId,
  );
  await retry.click();
  await expect(alert).toContainText('Index is changing. Retry later.');
  await expect(alert).not.toContainText(requestId);
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(input).toBeVisible();
  await expect(alert).toHaveCount(0);
});

test('retry opens the exact file without an original even with a duplicate name and timestamp', async ({
  page,
}) => {
  await library(page);
  await page.route('**/api/v1/knowledge/parsers**', (route) =>
    route.fulfill({ json: { code: 0, data: { parsers: [] } } }),
  );
  let attempts = 0;
  let linked = false;
  await page.route('**/api/v1/files/documents', (route) => {
    expect(route.request().postDataBuffer()?.toString()).toContain(
      'Updated handbook',
    );
    if (++attempts === 1) {
      return route.fulfill({
        status: 503,
        json: { msg: 'Storage unavailable' },
      });
    }
    return route.fulfill({ json: { code: 0, data: { file_id: 'upload' } } });
  });
  await page.route(basePath + '/files', (route) => {
    if (route.request().method() === 'POST') {
      expect(route.request().postDataJSON()).toEqual({ file_id: 'upload' });
      linked = true;
      return route.fulfill({
        json: { code: 0, data: { task_id: 7, file_uuid: 'new-guide' } },
      });
    }
    if (!linked) return route.fallback();
    const rows = [
      ...files,
      {
        ...files[0],
        uuid: 'new-guide',
        artifact_id: null,
        document_version: 1,
      },
    ];
    return route.fulfill({
      json: {
        code: 0,
        data: { files: rows.map((file) => ({ ...file, status: 'completed' })) },
      },
    });
  });
  await page.route(basePath + '/files/new-guide/document', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          file_id: 'new-guide',
          version: 1,
          markdown: '# Updated handbook',
        },
      },
    }),
  );
  await page.goto('/home/knowledge?id=library');
  await expect(
    page.getByRole('heading', { name: 'Departure guide' }),
  ).toBeVisible();
  const input = await openUpload(page);
  await input.setInputFiles({
    name: 'Handbook.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from('# Updated handbook'),
  });
  const dialog = page.getByRole('dialog', { name: 'Upload', exact: true });
  const alert = dialog.getByRole('alert');
  await dialog.getByRole('button', { name: 'Upload', exact: true }).click();
  await expect(alert).toContainText('File upload failed');
  await expect(alert).toContainText('Storage unavailable');
  await expect(alert).toContainText('503');
  await expect(alert.getByRole('button')).toHaveCount(0);
  await expect(dialog.getByText('Handbook.md', { exact: true })).toBeVisible();
  await dialog.getByRole('button', { name: 'Retry', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expect(
    page.getByRole('heading', { name: 'Updated handbook' }),
  ).toBeVisible();
  expect(attempts).toBe(2);
});

test('a ZIP upload uses archive ingestion and keeps the workspace on both requests', async ({
  page,
}) => {
  await library(page);
  await page.route('**/api/v1/knowledge/parsers**', (route) =>
    route.fulfill({ json: { code: 0, data: { parsers: [] } } }),
  );
  await page.route('**/api/v1/files/documents', (route) => {
    expect(route.request().headers()['x-workspace-id']).toBe(
      'library-workspace',
    );
    return route.fulfill({
      json: { code: 0, data: { file_id: 'archive-id' } },
    });
  });
  let uploaded = false;
  await page.route(basePath + '/files', (route) => {
    if (route.request().method() !== 'POST') {
      if (uploaded) return route.fallback();
      return route.fulfill({ json: { code: 0, data: { files: [] } } });
    }
    expect(route.request().headers()['x-workspace-id']).toBe(
      'library-workspace',
    );
    expect(route.request().postDataJSON()).toEqual({ file_id: 'archive-id' });
    uploaded = true;
    return route.fulfill({ json: { code: 0, data: {} } });
  });
  await page.goto('/home/knowledge?id=library');
  await expect(page.getByText('No documents', { exact: true })).toBeVisible();
  const upload = page.getByRole('button', {
    name: 'Upload',
    exact: true,
  });
  const documentSidebar = page.locator('aside').filter({
    has: page.getByRole('heading', { name: /^Documents/, level: 2 }),
  });
  await expect(upload).toHaveCount(1);
  await expect(
    documentSidebar.getByRole('button', { name: 'New document', exact: true }),
  ).toBeVisible();
  await expect(upload.locator('svg')).toBeVisible();
  await expect(upload).toHaveText('');
  await upload.hover();
  await expect(page.getByRole('tooltip')).toHaveText('Upload');
  await upload.click();
  const linked = page.waitForRequest(
    (req) =>
      req.method() === 'POST' &&
      req.url().endsWith('/knowledge/bases/library/files'),
  );
  const input = page.locator('#file-upload');
  await input.setInputFiles({
    name: 'Archive.ZIP',
    mimeType: 'application/zip',
    buffer: Buffer.from('archive'),
  });
  await page
    .getByRole('dialog')
    .getByRole('button', { name: 'Upload', exact: true })
    .click();
  await linked;
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: 'Handbook.md', exact: true }),
  ).toBeVisible();
  await expect(upload).toHaveCount(1);
  await expect(upload).toHaveText('');
});

for (const mode of ['vector', 'hybrid']) {
  test('knowledge retrieval distance for ' + mode, async ({ page }) => {
    await library(page, false, mode);
    await page.route(basePath + '/retrieve', (route) =>
      route.fulfill({
        json: {
          code: 0,
          data: {
            results: [
              {
                id: 'match',
                metadata: { file_id: 'guide' },
                content: [{ type: 'text', text: 'Match' }],
                distance: 0.125,
              },
            ],
          },
        },
      }),
    );
    await page.goto('/home/knowledge?id=library');
    await page.getByRole('button', { name: 'Retrieve Test' }).click();
    await page.getByPlaceholder('Enter query text...').fill('query');
    await page.getByRole('button', { name: 'Query', exact: true }).click();
    await expect(page.getByText('Match', { exact: true })).toBeVisible();
    const distance = page.getByText(/Distance:\s*0\.1250/);
    if (mode === 'vector') await expect(distance).toBeVisible();
    else await expect(distance).toHaveCount(0);
  });
}

test('parser dropdown installs a matching parser without losing the file or uploading it early', async ({
  page,
}) => {
  await library(page);
  const { added } = await parserRoutes(page, false);
  let installed = false;
  let installs = 0;
  const parser = {
    plugin_id: 'acme/Sheets',
    name: { en_US: 'Sheets' },
    supported_mime_types: [xlsxType],
  };
  await page.route('**/api/v1/knowledge/parsers**', (route) =>
    route.fulfill({
      json: { code: 0, data: { parsers: installed ? [parser] : [] } },
    }),
  );
  await page.route('**/api/v1/marketplace/**/search', async (route) => {
    if (route.request().postDataJSON().component_filter !== 'Parser')
      return route.fallback();
    const plugin = {
      author: 'acme',
      name: 'Sheets',
      label: { en_US: 'Sheets' },
      description: { en_US: 'Read spreadsheets' },
      type: 'plugin',
      components: { Parser: 1 },
      latest_version: '1.2.0',
      install_count: 2,
    };
    return route.fulfill({
      json: { code: 0, data: { total: 1, extensions: [plugin] } },
    });
  });
  await page.route('**/api/v1/plugins/install/marketplace', (route) => {
    installs++;
    expect(route.request().postDataJSON()).toMatchObject({
      plugin_author: 'acme',
      plugin_name: 'Sheets',
      plugin_version: '1.2.0',
    });
    return route.fulfill({ json: { code: 0, data: { task_id: 44 } } });
  });
  await page.route('**/api/v1/system/tasks/44', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          id: 44,
          name: 'plugin-install-marketplace',
          runtime: { done: installed, exception: null },
          task_context: {
            current_action: 'Downloading',
            metadata: { progress_percent: 10 },
          },
        },
      },
    }),
  );
  await page.goto('/home/knowledge?id=library');
  const input = await openUpload(page);
  const dialog = page.getByRole('dialog', { name: 'Upload', exact: true });
  const select = dialog.getByRole('combobox', { name: 'Select Parser' });
  await input.setInputFiles({
    name: 'Budget.xlsx',
    mimeType: xlsxType,
    buffer: xlsxBytes,
  });
  await expect(dialog.getByRole('alert')).toContainText('No parser supports');
  await select.click();
  await expect(page.getByRole('option', { name: /LangRAG/ })).toHaveCount(0);
  const install = page.getByRole('button', { name: 'Install Sheets' });
  await install.click();
  await expect(install).toContainText('%');
  installed = true;
  await expect(install).toHaveCount(0, { timeout: 15000 });
  await expect(dialog.getByRole('alert')).toHaveCount(0);
  await parserSettings(page).click();
  await expect(select).toContainText('Sheets');
  await expect(dialog).toContainText('Budget.xlsx');
  expect(installs).toBe(1);
  expect(added).toEqual([]);
  await dialog.getByRole('button', { name: 'Upload', exact: true }).click();
  await expect.poll(() => added).toEqual(['acme/Sheets']);
});

test('parser defaults follow successful uploads per format and ignore stale choices', async ({
  page,
}) => {
  await library(page);
  const { added } = await parserRoutes(page, false);
  let removePreferred = false;
  await page.route('**/api/v1/knowledge/parsers**', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          parsers: (removePreferred ? ['Other'] : ['Other', 'Office']).map(
            (name) => ({
              plugin_id: 'acme/' + name,
              name: { en_US: name },
              supported_mime_types: ['application/pdf', 'text/plain'],
            }),
          ),
        },
      },
    }),
  );
  await page.goto('/home/knowledge?id=library');
  const dialog = page.getByRole('dialog', { name: 'Upload', exact: true });
  const select = dialog.getByRole('combobox', { name: 'Select Parser' });
  async function pick(name: string) {
    const input = await openUpload(page);
    await input.setInputFiles({
      name,
      mimeType: '',
      buffer: Buffer.from('%PDF-1.4'),
    });
    await expect(dialog.getByText(name, { exact: true })).toBeVisible();
    await parserSettings(page).click();
  }
  await pick('First.PDF');
  await select.click();
  await page.getByRole('option', { name: /Office/ }).click();
  await dialog.getByRole('button', { name: 'Upload', exact: true }).click();
  await expect.poll(() => added).toEqual(['acme/Office']);
  await expect(dialog).toHaveCount(0);
  await page.reload();
  await pick('Second.pdf');
  await expect(select).toContainText('Office');
  await select.click();
  await page.getByRole('option', { name: /Other/ }).click();
  await dialog.getByRole('button', { name: 'Close' }).click();
  await expect(dialog).toHaveCount(0);
  await pick('Note.txt');
  await expect(select).toContainText('LangRAG');
  await dialog.getByRole('button', { name: 'Close' }).click();
  await expect(dialog).toHaveCount(0);
  await pick('Third.pdf');
  await expect(select).toContainText('Office');
  await dialog.getByRole('button', { name: 'Close' }).click();
  await expect(dialog).toHaveCount(0);
  removePreferred = true;
  await pick('Fourth.pdf');
  await expect(select).toContainText('LangRAG');
  expect(added).toEqual(['acme/Office']);
});

test('batch upload keeps independent parser selections and retries only failed files', async ({
  page,
}) => {
  await library(page);
  let checks = 0;
  await page.route('**/api/v1/knowledge/parsers**', (route) => {
    const type = new URL(route.request().url()).searchParams.get('mime_type');
    if (type === 'application/pdf') checks++;
    return route.fulfill({
      json: {
        code: 0,
        data: {
          parsers: [
            {
              plugin_id: 'acme/Office',
              name: { en_US: 'Office' },
              supported_mime_types: ['application/pdf'],
            },
          ],
        },
      },
    });
  });
  const files: string[] = [];
  const imports: object[] = [];
  await page.route('**/api/v1/files/documents', (route) => {
    const name = route
      .request()
      .postDataBuffer()!
      .toString()
      .match(/filename="([^"]+)"/)![1];
    files.push(name);
    return route.fulfill({ json: { code: 0, data: { file_id: name } } });
  });
  await page.route(basePath + '/files', (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    imports.push(route.request().postDataJSON());
    if (imports.length === 2)
      return route.fulfill({
        status: 400,
        json: { code: 400, msg: 'Import stopped' },
      });
    return route.fulfill({ json: { code: 0, data: { task_id: 1 } } });
  });
  await page.goto('/home/knowledge?id=library');
  const input = await openUpload(page);
  await input.setInputFiles(
    ['First.pdf', 'Next.pdf'].map((name) => ({
      name,
      mimeType: 'application/pdf',
      buffer: Buffer.from('%PDF-1.4'),
    })),
  );
  const dialog = page.getByRole('dialog', { name: 'Upload', exact: true });
  const picker = (name: string) =>
    dialog.getByRole('listitem', { name }).getByRole('combobox');
  await parserSettings(page).click();
  await picker('Next.pdf').click();
  await page.getByRole('option', { name: /Office/ }).click();
  await drop(page, 'Third.txt', 'text/plain', Buffer.from('third'));
  await expect(picker('Third.txt')).toContainText('LangRAG');
  await expect(picker('First.pdf')).toContainText('LangRAG');
  await expect(picker('Next.pdf')).toContainText('Office');
  expect(checks).toBe(1);
  expect(files).toEqual([]);
  await dialog.getByRole('button', { name: 'Upload (3)' }).click();
  await expect(dialog.getByRole('alert')).toContainText('Import stopped');
  const retry = dialog.getByRole('button', { name: 'Retry' });
  await expect(retry).toBeEnabled();
  expect(imports).toEqual([
    { file_id: 'First.pdf' },
    { file_id: 'Next.pdf', parser_plugin_id: 'acme/Office' },
    { file_id: 'Third.txt' },
  ]);
  await retry.click();
  await expect(dialog).toHaveCount(0);
  expect(files).toEqual(['First.pdf', 'Next.pdf', 'Third.txt', 'Next.pdf']);
  expect(imports[3]).toEqual(imports[1]);
});

test('dropping multiple files isolates invalid rows even with duplicate names', async ({
  page,
}) => {
  await library(page);
  const { added } = await parserRoutes(page, false);
  await page.goto('/home/knowledge?id=library');
  await openUpload(page);
  const data = await page.evaluateHandle(() => {
    const transfer = new DataTransfer();
    for (const content of ['', 'notes'])
      transfer.items.add(
        new File([content], 'same.txt', { type: 'text/plain' }),
      );
    return transfer;
  });
  await page
    .locator('label:has(#file-upload)')
    .dispatchEvent('drop', { dataTransfer: data });
  const dialog = page.getByRole('dialog', { name: 'Upload', exact: true });
  await expect(dialog.getByRole('listitem')).toHaveCount(2);
  await expect(parserSettings(page)).toBeEnabled();
  await expect(dialog.getByRole('combobox')).toHaveCount(0);
  await dialog
    .getByRole('listitem')
    .filter({ has: page.getByRole('alert') })
    .getByRole('button', { name: /Remove/ })
    .click();
  await dialog.getByRole('button', { name: 'Upload', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(added).toHaveLength(1);
});

test('the built-in parser shares the engine icon between the selected value and menu', async ({
  page,
}) => {
  await library(page);
  const { added } = await parserRoutes(page, false);
  let requests = 0;
  await page.route(
    '**/api/v1/plugins/langbot-team/LangRAG/authenticated-icon',
    (route) => {
      expect(route.request().headers()['x-workspace-id']).toBe(
        'library-workspace',
      );
      requests++;
      return route.fulfill({
        contentType: 'image/svg+xml',
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48"><rect width="48" height="48" fill="blue"/></svg>',
      });
    },
  );
  await page.goto('/home/knowledge?id=library');
  const input = await openUpload(page);
  await input.setInputFiles({
    name: 'Notes.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from('# Notes'),
  });
  await parserSettings(page).click();
  const picker = page.getByRole('combobox', { name: 'Select Parser' });
  await expect(picker).toContainText('LangRAG');
  const icon = picker.locator('img');
  await expect(icon).toHaveJSProperty('naturalWidth', 48);
  const url = await icon.getAttribute('src');
  await picker.click();
  const option = page.getByRole('option', { name: /LangRAG/ });
  await expect(option.locator('img')).toHaveAttribute('src', url!);
  await expect(option.locator('img')).toHaveJSProperty('naturalWidth', 48);
  await option.click();
  expect(requests).toBe(1);
  await page
    .getByRole('dialog')
    .getByRole('button', { name: 'Upload', exact: true })
    .click();
  await expect.poll(() => added).toEqual([undefined]);
});

test('a common parser applies to the batch and can be overridden on individual files', async ({
  page,
}) => {
  await library(page);
  const { added } = await parserRoutes(page, false);
  await page.route('**/api/v1/knowledge/parsers**', (route) => {
    const type = new URL(route.request().url()).searchParams.get('mime_type');
    const parsers = [
      {
        plugin_id: 'acme/Office',
        name: { en_US: 'Office' },
        supported_mime_types: ['application/pdf', 'text/plain'],
      },
      {
        plugin_id: 'acme/PDF',
        name: { en_US: 'PDF only' },
        supported_mime_types: ['application/pdf'],
      },
    ].filter((parser) => !type || parser.supported_mime_types.includes(type));
    return route.fulfill({ json: { code: 0, data: { parsers } } });
  });
  await page.goto('/home/knowledge?id=library');
  const input = await openUpload(page);
  const dialog = page.getByRole('dialog', { name: 'Upload', exact: true });
  const all = dialog.getByRole('combobox', { name: 'Parser for all files' });
  const picker = (name: string) =>
    dialog.getByRole('listitem', { name }).getByRole('combobox');
  await input.setInputFiles([
    {
      name: 'Guide.pdf',
      mimeType: 'application/pdf',
      buffer: Buffer.from('%PDF-1.4'),
    },
    { name: 'Notes.txt', mimeType: 'text/plain', buffer: Buffer.from('hello') },
  ]);
  await expect(parserSettings(page)).toBeEnabled();
  await expect(dialog.getByRole('combobox')).toHaveCount(0);
  await parserSettings(page).click();
  await expect(all).toContainText('LangRAG');
  await all.click();
  await expect(page.getByRole('option', { name: /PDF only/ })).toHaveCount(0);
  await page.getByRole('option', { name: /Office/ }).click();
  await expect(picker('Guide.pdf')).toContainText('Office');
  await expect(picker('Notes.txt')).toContainText('Office');
  await picker('Guide.pdf').click();
  await page.getByRole('option', { name: /PDF only/ }).click();
  await expect(all).toContainText('Mixed parsers');
  await expect(picker('Notes.txt')).toContainText('Office');
  await all.click();
  await page.getByRole('option', { name: /LangRAG/ }).click();
  await expect(picker('Guide.pdf')).toContainText('LangRAG');
  await expect(picker('Notes.txt')).toContainText('LangRAG');
  await picker('Guide.pdf').click();
  await page.getByRole('option', { name: /PDF only/ }).click();
  await parserSettings(page).click();
  await expect(dialog.getByRole('combobox')).toHaveCount(0);
  expect(added).toEqual([]);
  await dialog.getByRole('button', { name: 'Upload (2)' }).click();
  await expect(dialog).toHaveCount(0);
  expect(added).toEqual(['acme/PDF', undefined]);
});

test('incompatible formats keep their own parser and the common picker follows removals', async ({
  page,
}) => {
  await library(page);
  await parserRoutes(page, true);
  await page.goto('/home/knowledge?id=library');
  const input = await openUpload(page);
  await input.setInputFiles([
    { name: 'Budget.xlsx', mimeType: xlsxType, buffer: xlsxBytes },
    ...['A.txt', 'B.txt'].map((name) => ({
      name,
      mimeType: 'text/plain',
      buffer: Buffer.from(name),
    })),
  ]);
  const dialog = page.getByRole('dialog', { name: 'Upload', exact: true });
  const all = dialog.getByRole('combobox', { name: 'Parser for all files' });
  await expect(parserSettings(page)).toBeEnabled();
  await expect(dialog).not.toContainText('No parser supports all these files');
  await parserSettings(page).click();
  await expect(dialog).toContainText('No parser supports all these files');
  await expect(all).toHaveCount(0);
  await expect(
    dialog.getByRole('listitem', { name: 'Budget.xlsx' }).getByRole('combobox'),
  ).toContainText('Sheets');
  await dialog.getByRole('button', { name: 'Remove Budget.xlsx' }).click();
  await expect(all).toContainText('LangRAG');
  await dialog.getByRole('button', { name: 'Remove B.txt' }).click();
  await expect(all).toHaveCount(0);
  await expect(dialog.getByRole('combobox')).toContainText('LangRAG');
});

test('only unmatched files prompt for a parser while compatible files upload directly', async ({
  page,
}) => {
  await library(page);
  const { added } = await parserRoutes(page, false);
  await page.goto('/home/knowledge?id=library');
  const input = await openUpload(page);
  await input.setInputFiles([
    {
      name: 'Notes.md',
      mimeType: 'text/markdown',
      buffer: Buffer.from('# Notes'),
    },
    { name: 'Budget.xlsx', mimeType: xlsxType, buffer: xlsxBytes },
  ]);
  const dialog = page.getByRole('dialog', { name: 'Upload', exact: true });
  const notes = dialog.getByRole('listitem', { name: 'Notes.md' });
  const sheet = dialog.getByRole('listitem', { name: 'Budget.xlsx' });
  await expect(sheet.getByRole('alert')).toContainText('No parser supports');
  await expect(sheet.getByRole('combobox')).toBeEnabled();
  await expect(notes.getByRole('combobox')).toHaveCount(0);
  await expect(dialog.getByRole('combobox')).toHaveCount(1);
  await dialog.getByRole('button', { name: 'Upload (1)' }).click();
  await expect(notes.getByRole('status')).toHaveText('Submitted');
  await expect(sheet.getByRole('combobox')).toBeEnabled();
  expect(added).toEqual([undefined]);
});
