import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

test.use({ timezoneId: 'Asia/Shanghai' });

async function chooseAction(page: Page, name: string) {
  await page
    .locator('[data-knowledge-reader] header')
    .getByRole('button', { name, exact: true })
    .click();
}

const base = '**/api/v1/knowledge/bases/editing';
const keep =
  '---\ntopic: travel\n---\n\nSee [timetable][pdf].\n\n[pdf]: board.pdf "Timetable"';
async function library(page: Page, mode = 'full_text', viewer = false) {
  const ws = makeWorkspaceEntry('editor-workspace', 'Editor', 'local');
  if (viewer) {
    ws.membership.role = 'viewer';
    ws.permissions = ['workspace.view', 'resource.view'];
  }
  await installLangBotApiMocks(page, { authenticated: true, workspaces: [ws] });
  const engine = {
    plugin_id: 'langbot-team/LangRAG',
    name: { en_US: 'LangRAG' },
    capabilities: ['doc_ingestion', 'doc_parsing'],
    creation_schema: [],
    retrieval_schema: [],
  };
  await page.route(base, (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          base: {
            uuid: 'editing',
            name: 'Library',
            initialized: true,
            retrieval_mode: mode,
            knowledge_engine_plugin_id: engine.plugin_id,
            knowledge_engine: engine,
          },
        },
      },
    }),
  );
  const names: Record<string, string> = {
    pdf: 'board.pdf',
    references: 'links.md',
  };
  const texts: Record<string, string[]> = {
    pdf: ['Train at 8'],
    references: [keep],
  };
  const displayNames: Record<string, string> = {};
  let failNextSave = 0;
  const mutations: string[] = [];
  await page.route(base + '/**', async (route) => {
    const req = route.request();
    const parts = new URL(req.url()).pathname.split('/editing/')[1].split('/');
    const [area, id, resource, revision, action] = parts;
    expect(req.headers()['x-workspace-id']).toBe('editor-workspace');
    const ok = (data: object) => route.fulfill({ json: { code: 0, data } });
    const fail = (status: number) =>
      route.fulfill({
        status,
        json: {
          code: status === 409 ? 'knowledge_document_conflict' : status,
          msg: 'Save failed',
        },
      });
    if (area === 'files' && !id)
      return ok({
        files: Object.entries(names).map(([uuid, file_name]) => ({
          uuid,
          file_name,
          display_name: displayNames[uuid],
          artifact_id: uuid === 'new' ? null : 'art-' + uuid,
          status: 'completed',
          document_version:
            uuid !== 'new' && texts[uuid].length === 1 ? 0 : texts[uuid].length,
        })),
      });
    if (area === 'files' && id && !resource && req.method() === 'PATCH') {
      mutations.push('rename');
      displayNames[id] = req.postDataJSON().file_name;
      return ok({ display_name: displayNames[id] });
    }
    if (area === 'documents' && req.method() === 'POST') {
      mutations.push('create');
      const { name, markdown } = req.postDataJSON();
      names.new = name.endsWith('.md') ? name : name + '.md';
      texts.new = [markdown];
      return ok({ file_id: 'new', version: 1, markdown });
    }
    if (resource === 'original')
      return id === 'pdf'
        ? route.fulfill({
            contentType: 'application/pdf',
            body: '%PDF-1.4\n%%EOF',
          })
        : route.fulfill({ contentType: 'text/markdown', body: keep });
    const versions = texts[id];
    if (!versions) return fail(404);
    const head = () => ({
      file_id: id,
      version: versions.length,
      markdown: versions.at(-1),
    });
    if (resource === 'document' && req.method() === 'GET') return ok(head());
    if (resource === 'versions' && !revision)
      return ok({
        versions: versions
          .map((_, i) => ({
            version: i + 1,
            created_at: '2026-12-12T10:00:00',
          }))
          .reverse(),
      });
    if (resource === 'versions' && !action)
      return ok({
        version: Number(revision),
        markdown: versions[Number(revision) - 1],
        created_at: '2026-12-12T10:00:00',
      });
    if (
      (resource === 'document' && req.method() === 'PUT') ||
      action === 'restore'
    ) {
      mutations.push(action === 'restore' ? 'restore' : 'save');
      const { expected_version, markdown } = req.postDataJSON();
      if (expected_version !== versions.length) return fail(409);
      if (failNextSave) {
        const status = failNextSave;
        failNextSave = 0;
        return fail(status);
      }
      versions.push(
        action === 'restore' ? versions[Number(revision) - 1] : markdown,
      );
      return ok(head());
    }
    return route.fallback();
  });
  await page.goto('/home/knowledge?id=editing');
  return {
    texts,
    mutations,
    failSave: (status: number) => {
      failNextSave = status;
    },
  };
}

test('creates rich text, edits Markdown and restores a previous version', async ({
  page,
}) => {
  const { texts, mutations } = await library(page);
  const add = page.getByRole('button', { name: 'New document' });
  await add.click();
  const title = page.getByRole('textbox', { name: 'Document title' });
  await expect(title).toBeFocused();
  await title.fill('Trips');
  await title.press('Enter');
  const body = page.getByRole('textbox', { name: 'Document content' });
  await expect(body).toHaveAttribute('contenteditable', 'true');
  await expect(body).toBeFocused();
  await expect(
    page.getByRole('toolbar', { name: 'Text formatting' }),
  ).not.toBeVisible();
  await page.keyboard.type('Departures');
  await body.press('ControlOrMeta+a');
  await page
    .getByRole('toolbar', { name: 'Text formatting' })
    .getByRole('button', { name: 'Bold', exact: true })
    .click();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.locator('article strong')).toHaveText('Departures');
  expect(texts.new).toEqual(['**Departures**']);
  const position = await page.locator('article strong').boundingBox();
  await page.locator('article strong').click();
  await expect(body).toBeFocused();
  await expect(
    page.getByRole('button', { name: 'Save', exact: true }),
  ).toBeDisabled();
  expect(
    Math.abs(
      (await page.locator('article strong').boundingBox())!.y - position!.y,
    ),
  ).toBeLessThan(2);
  await chooseAction(page, 'Markdown source');
  await body.fill('# Return trip');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(
    page.getByRole('heading', { name: 'Return trip' }),
  ).toBeVisible();
  await chooseAction(page, 'Version history');
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /Version 1/ })
    .click();
  await expect(
    page.getByRole('dialog').locator('.markdown-body strong'),
  ).toHaveText('Departures');
  await page.getByRole('button', { name: 'Restore this version' }).click();
  await expect(page.locator('article strong')).toHaveText('Departures');
  expect(texts.new).toEqual([
    '**Departures**',
    '# Return trip',
    '**Departures**',
  ]);
  expect(mutations).toEqual(['create', 'save', 'restore']);
});

async function pasteScreenshot(page: Page, caption = '') {
  await page.evaluate(async (caption) => {
    const canvas = document.createElement('canvas');
    const png = await new Promise<Blob>((resolve) =>
      canvas.toBlob((blob) => resolve(blob!)),
    );
    const data: Record<string, Blob> = { 'image/png': png };
    if (caption)
      data['text/plain'] = new Blob([caption], { type: 'text/plain' });
    await navigator.clipboard.write([new ClipboardItem(data)]);
  }, caption);
  await page.keyboard.press('ControlOrMeta+v');
}

for (const source of [false, true]) {
  test(`queues screenshot pastes and keeps their text in ${source ? 'Markdown' : 'rich text'}`, async ({
    page,
    context,
  }) => {
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);
    const { texts } = await library(page);
    let release!: () => void;
    const pending = new Promise<void>((resolve) => {
      release = resolve;
    });
    let count = 0;
    await page.route(base + '/images**', async (route) => {
      if (route.request().method() !== 'POST')
        return route.fulfill({ status: 404 });
      const n = ++count;
      if (n === 1) await pending;
      const id = 'art_' + String(n).repeat(32);
      return route.fulfill({ json: { code: 0, data: { id } } });
    });
    await page.getByRole('button', { name: 'New document' }).click();
    const title = page.getByRole('textbox', { name: 'Document title' });
    await title.fill('Screenshots');
    await title.press('Enter');
    if (source) await chooseAction(page, 'Markdown source');
    const body = page.getByRole('textbox', { name: 'Document content' });
    await expect(body).toBeFocused();
    await page.keyboard.type('AC');
    await page.keyboard.press('ArrowLeft');
    const save = page.getByRole('button', { name: 'Save', exact: true });
    try {
      await pasteScreenshot(page);
      await expect.poll(() => count).toBe(1);
      await expect(save).toBeDisabled();
      await pasteScreenshot(page, 'B');
    } finally {
      release();
    }
    await expect(save).toBeEnabled();
    await save.click();
    await expect.poll(() => texts.new?.length).toBe(1);
    expect(texts.new[0]).toBe(
      'A![image](kb-image:art_' +
        '1'.repeat(32) +
        ')B![image](kb-image:art_' +
        '2'.repeat(32) +
        ')C',
    );
    expect(count).toBe(2);
  });
}

test('explains missing image data on web paste without loading the remote image', async ({
  page,
  context,
}) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  await library(page);
  let requests = 0;
  await page.route('https://example.com/**', (route) => {
    requests++;
    return route.abort();
  });
  await page.getByRole('button', { name: 'New document' }).click();
  const body = page.getByRole('textbox', { name: 'Document content' });
  await body.focus();
  await page.evaluate(async () => {
    const html = '<b>Before</b><img src="https://example.com/remote.png">After';
    await navigator.clipboard.write([
      new ClipboardItem({
        'text/html': new Blob([html], { type: 'text/html' }),
        'text/plain': new Blob(['BeforeAfter'], { type: 'text/plain' }),
      }),
    ]);
  });
  await page.keyboard.press('ControlOrMeta+v');
  await expect(body).toHaveText('BeforeAfter');
  await expect(
    page.getByRole('alert').filter({ hasText: /screenshot/i }),
  ).toBeVisible();
  expect(requests).toBe(0);
});

test('pastes a single embedded HTML image once and retains a selection on a missing image', async ({
  page,
  context,
}) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  const { texts } = await library(page);
  let uploads = 0;
  const id = 'art_' + 'f'.repeat(32);
  await page.route(base + '/images**', (route) => {
    if (route.request().method() === 'POST') uploads++;
    return route.fulfill({ json: { code: 0, data: { id } } });
  });
  await page.getByRole('button', { name: 'New document' }).click();
  await chooseAction(page, 'Markdown source');
  const body = page.getByRole('textbox', { name: 'Document content' });
  await body.fill('Original');
  await body.press('ControlOrMeta+a');
  const paste = async (embedded: boolean) => {
    await page.evaluate(async (embedded) => {
      const src = embedded
        ? document.createElement('canvas').toDataURL()
        : 'https://example.com/remote.png';
      const html = new Blob(['<img src="' + src + '">'], { type: 'text/html' });
      await navigator.clipboard.write([
        new ClipboardItem({ 'text/html': html }),
      ]);
    }, embedded);
    await page.keyboard.press('ControlOrMeta+v');
  };
  await paste(false);
  await expect(
    page.getByRole('alert').filter({ hasText: /screenshot/i }),
  ).toBeVisible();
  await expect(body).toHaveValue('Original');
  await paste(true);
  const markdown = '![image](kb-image:' + id + ')';
  await expect(body).toHaveValue(markdown);
  await expect(
    page.getByRole('alert').filter({ hasText: /screenshot/i }),
  ).toHaveCount(0);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => texts.new).toEqual([markdown]);
  expect(uploads).toBe(1);
});

test('offers conversion for a retained Word file only on explicit edit', async ({
  page,
}) => {
  const { mutations } = await library(page);
  let reads = 0;
  await page.route(base + '/files', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          files: [
            {
              uuid: 'word',
              file_name: 'Overview.docx',
              artifact_id: 'retained',
              status: 'completed',
              document_version: reads ? 1 : 0,
            },
          ],
        },
      },
    }),
  );
  await page.route(base + '/files/word/document', (route) => {
    reads++;
    return route.fulfill({
      json: {
        code: 0,
        data: { file_id: 'word', version: 1, markdown: 'Original text' },
      },
    });
  });
  await page.reload();
  const convert = page.getByRole('button', {
    name: 'Convert to Markdown and edit',
  });
  await expect(convert).toBeVisible();
  expect(reads).toBe(0);
  await convert.click();
  await expect(
    page.getByRole('textbox', { name: 'Document content' }),
  ).toHaveText('Original text');
  expect(reads).toBe(1);
  await page.getByRole('textbox', { name: 'Document content' }).fill('Draft');
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(page.locator('article')).toContainText('Original text');
  await expect(convert).toHaveCount(0);
  expect(mutations).toEqual([]);
});

test('viewers see a retained PDF without actions that require a first conversion', async ({
  page,
}) => {
  await library(page, 'hybrid', true);
  await expect(page.locator('iframe[title="board.pdf"]')).toBeVisible();
  for (const name of [
    'Parsed text',
    'Version history',
    'Edit',
    'Convert to Markdown and edit',
  ])
    await expect(page.getByRole('button', { name, exact: true })).toHaveCount(
      0,
    );
});

test('pasting an image and selecting a file in source mode keep compact references across edits', async ({
  page,
}) => {
  const { texts } = await library(page);
  const png = await page.evaluate(
    () => document.createElement('canvas').toDataURL().split(',')[1],
  );
  const uploaded: string[] = [];
  await page.route(base + '/images**', async (route) => {
    const req = route.request();
    expect(req.headers()['x-workspace-id']).toBe('editor-workspace');
    if (req.method() === 'GET')
      return route.fulfill({
        contentType: 'image/png',
        body: Buffer.from(png, 'base64'),
      });
    expect(req.postDataBuffer()).toEqual(Buffer.from(png, 'base64'));
    uploaded.push(new URL(req.url()).searchParams.get('filename')!);
    const id = 'art_' + String(uploaded.length).repeat(32);
    return route.fulfill({ json: { code: 0, data: { id } } });
  });
  await page.getByRole('button', { name: 'New document' }).click();
  const title = page.getByRole('textbox', { name: 'Document title' });
  await title.fill('Maps');
  await title.press('Enter');
  const body = page.getByRole('textbox', { name: 'Document content' });
  await expect(body).toBeFocused();
  await page.keyboard.type('Entrance');
  await body.evaluate((el, data) => {
    const clipboardData = new DataTransfer();
    const bytes = Uint8Array.from(atob(data), (c) => c.charCodeAt(0));
    clipboardData.items.add(
      new File([bytes], 'north.png', { type: 'image/png' }),
    );
    el.dispatchEvent(
      new ClipboardEvent('paste', {
        bubbles: true,
        cancelable: true,
        clipboardData,
      }),
    );
  }, png);
  // ProseMirror also inserts empty separator images beside inline atoms.
  const images = body.locator('.kb-image img');
  await expect(images).toHaveCount(1);
  await expect(images.first()).toHaveAttribute('alt', 'north');
  await chooseAction(page, 'Markdown source');
  const first = 'Entrance![north](kb-image:art_' + '1'.repeat(32) + ')';
  await expect(body).toHaveValue(first);
  await body.press('ControlOrMeta+a');
  await body.press('ArrowRight');
  const chooser = page.waitForEvent('filechooser');
  await page.getByRole('button', { name: 'Insert image' }).click();
  await (
    await chooser
  ).setFiles({
    name: 'south.png',
    mimeType: 'image/png',
    buffer: Buffer.from(png, 'base64'),
  });
  const both = first + '![south](kb-image:art_' + '2'.repeat(32) + ')';
  await expect(body).toHaveValue(both);
  expect(uploaded).toEqual(['north.png', 'south.png']);
  await chooseAction(page, 'Rich text');
  await expect(images).toHaveCount(2);
  await expect(images.last()).toHaveAttribute('alt', 'south');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.locator('article .kb-image img')).toHaveCount(2);
  expect(texts.new).toEqual([both]);
});

test('rejects an oversized dropped image and keeps the draft if the upload fails', async ({
  page,
}) => {
  await library(page);
  let requests = 0;
  await page.route(base + '/images**', (route) => {
    requests++;
    return route.fulfill({
      status: requests === 1 ? 413 : 400,
      json: {
        code:
          requests === 1
            ? 'knowledge_image_too_large'
            : 'knowledge_invalid_image',
        msg: 'backend detail',
      },
    });
  });
  await page.getByRole('button', { name: 'New document' }).click();
  const body = page.getByRole('textbox', { name: 'Document content' });
  await body.fill('Keep this text');
  const drop = (size: number) =>
    body.evaluate((el, n) => {
      const dataTransfer = new DataTransfer();
      dataTransfer.items.add(
        new File([new Uint8Array(n)], 'map.png', { type: 'image/png' }),
      );
      el.dispatchEvent(
        new DragEvent('drop', {
          dataTransfer,
          bubbles: true,
          cancelable: true,
        }),
      );
    }, size);
  await drop(10 * 1024 * 1024 + 1);
  await expect(
    page.getByRole('alert').filter({ hasText: '10 MiB' }),
  ).toBeVisible();
  expect(requests).toBe(0);
  await drop(128);
  await expect(
    page.getByRole('alert').filter({ hasText: '32,768 pixels' }),
  ).toBeVisible();
  expect(requests).toBe(1);
  await drop(128);
  await expect(
    page.getByRole('alert').filter({ hasText: 'single-frame PNG' }),
  ).toBeVisible();
  expect(requests).toBe(2);
  await expect(body).toHaveText('Keep this text');
  await expect(
    page.getByRole('button', { name: 'Save', exact: true }),
  ).toBeEnabled();
  await page.route(base + '/documents', (route) =>
    route.fulfill({
      status: 413,
      json: { code: 'knowledge_image_budget', msg: 'backend detail' },
    }),
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(
    page.getByRole('alert').filter({ hasText: /32 images.*40 MiB/ }),
  ).toBeVisible();
  await expect(body).toHaveText('Keep this text');
});

test('preserves source syntax, drafts, and original Markdown across edits', async ({
  page,
}) => {
  const { texts, failSave } = await library(page, 'hybrid');
  await page.getByRole('button', { name: 'links.md', exact: true }).click();
  await chooseAction(page, 'Edit');
  const body = page.getByRole('textbox', { name: 'Document content' });
  await expect(body).toHaveValue(keep);
  await body.fill(keep + '\n\nChanged');
  await page.getByRole('button', { name: 'board.pdf', exact: true }).click();
  await page.getByRole('button', { name: 'links.md', exact: true }).click();
  await expect(body).toHaveValue(keep + '\n\nChanged');
  failSave(503);
  const save = page.getByRole('button', { name: 'Save', exact: true });
  await save.click();
  await expect(body).toHaveValue(keep + '\n\nChanged');
  await expect(
    page.getByRole('alert').filter({ hasText: 'Save failed' }),
  ).toBeVisible();
  await save.click();
  await expect(page.locator('article')).toContainText('Changed');
  await chooseAction(page, 'Original file');
  await expect(page.locator('article')).not.toContainText('Changed');
  await chooseAction(page, 'Document content');
  await expect(page.locator('article')).toContainText('Changed');
  expect(texts.references[1]).toBe(keep + '\n\nChanged');
});

test('keeps the PDF original and detects stale edits to parsed text', async ({
  page,
}) => {
  const { texts } = await library(page, 'hybrid');
  await expect(
    page.frameLocator('iframe[title="board.pdf"]').owner(),
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Parsed text' }),
  ).toHaveAttribute('title', /The agent uses extracted text and images/);
  await page.getByRole('button', { name: 'Parsed text' }).click();
  await expect(page.locator('article .markdown-body')).toHaveText('Train at 8');
  await chooseAction(page, 'Edit');
  await chooseAction(page, 'Markdown source');
  const body = page.getByRole('textbox', { name: 'Document content' });
  await body.fill('Train at 9');
  texts.pdf.push('Train at 10');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.getByText(/A newer version was saved/)).toBeVisible();
  await expect(body).toHaveValue('Train at 9');
  expect(texts.pdf).toEqual(['Train at 8', 'Train at 10']);
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await page.getByRole('button', { name: 'Parsed text' }).click();
  await expect(page.locator('article .markdown-body')).toHaveText(
    'Train at 10',
  );
  await chooseAction(page, 'Edit');
  await chooseAction(page, 'Markdown source');
  await body.fill('Train at 11');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.locator('article .markdown-body')).toHaveText(
    'Train at 11',
  );
  await page.getByRole('button', { name: 'links.md', exact: true }).click();
  await page.getByRole('button', { name: 'board.pdf', exact: true }).click();
  await expect(page.locator('article .markdown-body')).toHaveText(
    'Train at 11',
  );
  await expect(
    page.getByRole('button', { name: 'Parsed text' }),
  ).toHaveAttribute('aria-pressed', 'true');
  await page.getByRole('button', { name: 'Original file' }).click();
  await expect(page.locator('iframe[title="board.pdf"]')).toBeVisible();
});

test('new documents remain separate in the directory and leaving warns about unsaved drafts', async ({
  page,
}) => {
  const { mutations } = await library(page);
  const add = page.getByRole('button', { name: 'New document' });
  const title = page.getByRole('textbox', { name: 'Document title' });
  const body = page.getByRole('textbox', { name: 'Document content' });
  for (const name of ['Outbound v1.0', 'Inbound']) {
    await add.click();
    await expect(title).toBeFocused();
    await expect(title).toHaveValue('');
    await title.fill(name);
    await title.press('Enter');
    await expect(body).toBeFocused();
    await body.fill('Timetable for ' + name);
  }
  await page.getByRole('button', { name: 'board.pdf', exact: true }).click();
  await expect(page.getByRole('button', { name: /Draft$/ })).toHaveCount(2);
  await page.getByRole('button', { name: 'Outbound v1.0 Draft' }).click();
  await expect(body).toHaveText('Timetable for Outbound v1.0');
  await page.getByRole('button', { name: 'Knowledge base settings' }).click();
  const settings = page.getByRole('dialog', {
    name: 'Knowledge base settings',
  });
  await expect(settings).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(settings).toHaveCount(0);
  await expect(body).toHaveText('Timetable for Outbound v1.0');
  await page
    .getByRole('navigation', { name: 'breadcrumb' })
    .getByRole('link', { name: 'Knowledge', exact: true })
    .click();
  const dialog = page.getByRole('dialog', { name: 'Discard changes' });
  await expect(dialog).toBeVisible();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(body).toHaveText('Timetable for Outbound v1.0');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(
    page.getByRole('button', { name: 'Outbound v1.0.md', exact: true }),
  ).toBeVisible();
  await page.getByRole('button', { name: 'Inbound Draft' }).click();
  await expect(body).toHaveText('Timetable for Inbound');
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(page.getByRole('button', { name: /Draft$/ })).toHaveCount(0);
  expect(mutations).toEqual(['create']);
});

test('switching away and back during a slow create cannot issue a second POST', async ({
  page,
}) => {
  const { mutations } = await library(page);
  let release!: () => void;
  const resume = new Promise<void>((resolve) => {
    release = resolve;
  });
  let requests = 0;
  await page.route(base + '/documents', async (route) => {
    requests++;
    await resume;
    await route.fallback();
  });
  await page.getByRole('button', { name: 'New document' }).click();
  await page
    .getByRole('textbox', { name: 'Document title' })
    .fill('Departures');
  await page
    .getByRole('textbox', { name: 'Document content' })
    .fill('Train at 3');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => requests).toBe(1);
  await page.getByRole('button', { name: 'board.pdf', exact: true }).click();
  await page.getByRole('button', { name: /Departures Saving/ }).click();
  await expect(
    page.getByRole('textbox', { name: 'Document title' }),
  ).toBeDisabled();
  await expect(
    page
      .getByRole('button', { name: /Saving/ })
      .and(page.locator('header button')),
  ).toBeDisabled();
  release();
  const saved = page.getByRole('button', {
    name: 'Departures.md',
    exact: true,
  });
  await expect(saved).toHaveAttribute('aria-current', 'true');
  await expect(page.locator('article .markdown-body')).toHaveText('Train at 3');
  await chooseAction(page, 'Markdown source');
  await page
    .getByRole('textbox', { name: 'Document content' })
    .fill('Train at 4');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.locator('article .markdown-body')).toHaveText('Train at 4');
  expect(requests).toBe(1);
  expect(mutations).toEqual(['create', 'save']);
});

test('a title alone saves a new document that can be filled in later', async ({
  page,
}) => {
  const { texts, mutations } = await library(page);
  await page.getByRole('button', { name: 'New document' }).click();
  const title = page.getByRole('textbox', { name: 'Document title' });
  const save = page.getByRole('button', { name: 'Save', exact: true });
  await title.fill('   ');
  await expect(save).toBeDisabled();
  await title.press('Control+s');
  await title.fill('测试文档');
  await expect(save).toBeEnabled();
  await save.click();
  await expect(
    page.getByRole('button', { name: '测试文档.md', exact: true }),
  ).toBeVisible();
  expect(mutations).toEqual(['create']);
  expect(texts.new).toEqual(['']);
  await chooseAction(page, 'Edit');
  await page
    .getByRole('textbox', { name: 'Document content' })
    .fill('First note');
  await save.click();
  await expect(page.locator('article')).toContainText('First note');
  expect(texts.new).toEqual(['', 'First note']);
});

test('an untitled draft with content can be saved without a filename', async ({
  page,
}) => {
  const { texts } = await library(page);
  await page.getByRole('button', { name: 'New document' }).click();
  await page
    .getByRole('textbox', { name: 'Document content' })
    .fill('Departure note');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(
    page.getByRole('button', { name: 'Untitled.md', exact: true }),
  ).toBeVisible();
  expect(texts.new).toEqual(['Departure note']);
});

test('viewers can read latest revisions and inspect history without mutations', async ({
  page,
}) => {
  const { mutations } = await library(page, 'full_text', true);
  await page.getByRole('button', { name: 'links.md', exact: true }).click();
  await expect(page.locator('article')).toContainText('timetable');
  await expect(
    page.getByRole('button', { name: 'Edit', exact: true }),
  ).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'New document' })).toHaveCount(
    0,
  );
  await expect(page.getByRole('button', { name: /^Rename/ })).toHaveCount(0);
  await chooseAction(page, 'Version history');
  await expect(
    page.getByRole('dialog', { name: 'Version history' }),
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Restore this version' }),
  ).toHaveCount(0);
  expect(mutations).toEqual([]);
});

test('keeps a PDF readable if the parser cannot supply a complete document', async ({
  page,
}) => {
  const { mutations } = await library(page);
  await page.route(base + '/files/pdf/document', (route) =>
    route.fulfill({
      status: 422,
      json: {
        code: 'knowledge_document_unavailable',
        msg: 'This file has no complete editable text',
      },
    }),
  );
  await page.getByRole('button', { name: 'Parsed text' }).click();
  await expect(
    page.getByText('The full document text is unavailable for editing.'),
  ).toBeVisible();
  await expect(page.locator('iframe[title="board.pdf"]')).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Edit', exact: true }),
  ).toHaveCount(0);
  expect(mutations).toEqual([]);
});

for (const mode of ['legacy', 'vector']) {
  test(`${mode} libraries retain upload and original preview without an editor`, async ({
    page,
  }) => {
    await library(page, mode);
    await expect(page.locator('iframe[title="board.pdf"]')).toBeVisible();
    await expect(
      page.getByRole('button', { name: 'Edit', exact: true }),
    ).toHaveCount(0);
    await expect(
      page.getByRole('button', { name: 'Markdown source' }),
    ).toHaveCount(0);
    await page.getByRole('button', { name: 'Upload', exact: true }).click();
    await expect(page.getByRole('dialog', { name: 'Upload' })).toBeVisible();
  });
}

test('a retained original still previews after its first revision expires', async ({
  page,
}) => {
  const { texts } = await library(page);
  texts.references.push('Second', 'Third', 'Current');
  let revisionReads = 0;
  await page.route(base + '/files/references/versions/*', (route) => {
    revisionReads++;
    return route.fulfill({ status: 404, json: { code: 'resource_not_found' } });
  });
  const bytes = [
    Buffer.from('d0d5c3fb', 'hex'),
    Buffer.from('fffe00002d4e000080f60100', 'hex'),
  ];
  await page.route(base + '/files/references/original', (route) =>
    route.fulfill({ contentType: 'text/markdown', body: bytes.shift()! }),
  );
  await page.reload();
  await page.getByRole('button', { name: 'links.md', exact: true }).click();
  const article = page.locator('article');
  for (const original of ['姓名', '中🚀']) {
    await expect(article).toContainText('Current');
    await chooseAction(page, 'Original file');
    await expect(article).toContainText(original);
    await expect(article).not.toContainText('Current');
    await chooseAction(page, 'Document content');
  }
  expect(revisionReads).toBe(0);
});

test('history refreshes a pruned selection and restores against the latest version', async ({
  page,
}) => {
  const { texts } = await library(page);
  const versions = texts.references;
  versions.push('Second', 'Third', 'Fourth');
  let lists = 0;
  const path = base + '/files/references/versions';
  await page.route(path, (route) => {
    lists++;
    const rows = versions
      .map((_, i) => ({ version: i + 1, created_at: '2026-12-12T10:00:00' }))
      .reverse();
    return route.fulfill({
      json: {
        code: 0,
        data: { versions: lists === 1 ? rows : rows.slice(0, 3) },
      },
    });
  });
  await page.route(path + '/1', (route) => {
    versions.push('Fifth');
    return route.fulfill({ status: 404, json: { code: 'resource_not_found' } });
  });
  await page.getByRole('button', { name: 'links.md', exact: true }).click();
  await chooseAction(page, 'Version history');
  const dialog = page.getByRole('dialog', { name: 'Version history' });
  const preview = dialog.locator('.markdown-body');
  const restore = dialog.getByRole('button', { name: 'Restore this version' });
  await expect(dialog).toContainText(
    'latest 3 versions, including the current one',
  );
  await expect(preview).toHaveText('Fourth');
  await dialog.getByRole('button', { name: /^Version 1\b/ }).click();
  await expect(dialog.getByRole('alert')).toContainText(
    'The document has changed',
  );
  await expect(preview).toHaveText('Fifth');
  await expect(dialog.locator('time')).toHaveCount(3);
  expect(lists).toBe(2);
  await dialog.getByRole('button', { name: /^Version 3\b/ }).click();
  await expect(preview).toHaveText('Third');
  versions.push('Sixth');
  await restore.click();
  await expect(preview).toHaveText('Sixth');
  await expect(dialog.getByRole('alert')).toContainText(
    'The document has changed',
  );
  await dialog.getByRole('button', { name: /^Version 4\b/ }).click();
  await restore.click();
  await expect(dialog).not.toBeVisible();
  await expect(page.locator('article')).toContainText('Fourth');
  expect(versions.length).toBe(7);
});

test('opens version one of existing Markdown and PDF originals before any edits', async ({
  page,
}) => {
  const { mutations } = await library(page);
  for (const [filename, content] of [
    ['links.md', 'timetable'],
    ['board.pdf', 'Train at 8'],
  ]) {
    await page.getByRole('button', { name: filename, exact: true }).click();
    if (filename.endsWith('.pdf'))
      await page.getByRole('button', { name: 'Parsed text' }).click();
    await chooseAction(page, 'Version history');
    const versions = page.getByRole('dialog', { name: 'Version history' });
    await expect(
      versions.getByRole('button', { name: /Version 1/ }),
    ).toHaveAttribute('aria-pressed', 'true');
    const localTime = await page.evaluate(() =>
      new Date('2026-12-12T10:00:00Z').toLocaleString('en-US'),
    );
    await expect(versions.locator('time')).toContainText(localTime);
    await expect(versions.locator('.markdown-body')).toContainText(content);
    await page.keyboard.press('Escape');
    await expect(versions).not.toBeVisible();
  }
  expect(mutations).toEqual([]);
});

test('inserts a heading with slash and saves with the keyboard', async ({
  page,
}) => {
  const { texts } = await library(page);
  await page.getByRole('button', { name: 'New document' }).click();
  const title = page.getByRole('textbox', { name: 'Document title' });
  await title.fill('Notes');
  await title.press('Enter');
  const content = page.getByRole('textbox', { name: 'Document content' });
  await expect(content).toBeFocused();
  await page.keyboard.type('/');
  const menu = page.getByRole('listbox', { name: 'Insert block' });
  await expect(menu).toBeVisible();
  await page.keyboard.press('ArrowDown');
  await page.keyboard.press('ArrowDown');
  await page.keyboard.press('Enter');
  await expect(menu).toBeHidden();
  await page.keyboard.type('Check in');
  await expect(content.locator('h2')).toHaveText('Check in');
  await page.keyboard.press('Control+s');
  await expect(page.locator('article h2')).toHaveText('Check in');
  await expect.poll(() => texts.new).toEqual(['## Check in']);
});

test('dragging in the reader preserves the selected text and the page position', async ({
  page,
}) => {
  const { texts } = await library(page);
  await page.getByRole('button', { name: 'New document' }).click();
  await page
    .getByRole('textbox', { name: 'Document title' })
    .fill('Instructions');
  await chooseAction(page, 'Markdown source');
  const content = page.getByRole('textbox', { name: 'Document content' });
  await content.fill('# Travel\n\nStart here.\n\nDepartures are on time.');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  const text = page.locator('article p').filter({ hasText: 'Departures' });
  const bounds = await text.evaluate((el) => {
    const range = document.createRange();
    range.setStart(el.firstChild!, 0);
    range.setEnd(el.firstChild!, 10);
    const r = range.getBoundingClientRect();
    return { x: r.left, y: r.top + r.height / 2, end: r.right };
  });
  await page.mouse.move(bounds.x + 1, bounds.y);
  await page.mouse.down();
  await page.mouse.move(bounds.end - 1, bounds.y, { steps: 8 });
  await page.mouse.up();
  const toolbar = page.getByRole('toolbar', { name: 'Text formatting' });
  await expect(toolbar).toBeVisible();
  await expect
    .poll(() => page.evaluate(() => window.getSelection()?.toString()))
    .toBe('Departures');
  const viewport = (await page
    .locator('article[data-kb-scroll]')
    .boundingBox())!;
  const bar = (await toolbar.boundingBox())!;
  const center = (bounds.x + bounds.end) / 2;
  // The toolbar may shift near the left edge, but it must stay in the pane and over the selection.
  expect(bar.x).toBeGreaterThanOrEqual(viewport.x);
  expect(bar.x + bar.width).toBeLessThanOrEqual(viewport.x + viewport.width);
  expect(center).toBeGreaterThan(bar.x);
  expect(center).toBeLessThan(bar.x + bar.width);
  const selection = await page.evaluate(() => {
    const rect = window.getSelection()!.getRangeAt(0).getBoundingClientRect();
    return { x: rect.left, y: rect.top + rect.height / 2 };
  });
  expect(Math.abs(selection.x - bounds.x)).toBeLessThan(2);
  expect(Math.abs(selection.y - bounds.y)).toBeLessThan(2);
  expect(Math.abs(bar.y + bar.height - bounds.y)).toBeLessThan(32);
  await toolbar.getByRole('button', { name: 'Bold', exact: true }).click();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect
    .poll(() => texts.new[1])
    .toBe('# Travel\n\nStart here.\n\n**Departures** are on time.');
});

test('clicking the title renames independently of the body and exposes document actions', async ({
  page,
}) => {
  const { texts, mutations } = await library(page);
  const header = page.locator('[data-knowledge-reader] header');
  await page.getByRole('button', { name: 'links.md', exact: true }).click();
  for (const name of ['Edit', 'Markdown source', 'Version history']) {
    await expect(
      header.getByRole('button', { name, exact: true }),
    ).toBeVisible();
  }
  const heading = page.locator('article .kb-title');
  await heading.getByText('links', { exact: true }).click();
  const title = page.getByRole('textbox', { name: 'Document title' });
  await expect(title).toBeFocused();
  await title.fill('Discard');
  await title.press('Escape');
  await expect(heading).toHaveText('links');
  expect(mutations).toEqual([]);
  await header.getByText('links.md').click();
  await title.fill('新标题');
  await title.press('Enter');
  await expect(heading).toHaveText('新标题');
  await expect(
    page.getByRole('button', { name: '新标题.md', exact: true }),
  ).toBeVisible();
  await heading.getByText('新标题').click();
  await title.fill('Notes');
  await page.locator('article .markdown-body p').first().click();
  const body = page.getByRole('textbox', { name: 'Document content' });
  await expect(body).toBeVisible();
  await expect(header).toContainText('Notes.md');
  expect(texts.references).toEqual([keep]);
  expect(mutations).toEqual(['rename', 'rename']);
  await body.fill(keep + '\n\nAdded');
  await header.getByText('Notes.md').click();
  await title.fill('Trips');
  await title.press('Enter');
  await expect(header).toContainText('Trips.md');
  await expect(body).toHaveValue(keep + '\n\nAdded');
  await chooseAction(page, 'Save');
  await expect(page.locator('article')).toContainText('Added');
  await expect(header).toContainText('Trips.md');
  expect(mutations).toEqual(['rename', 'rename', 'rename', 'save']);
});

test('the document toolbar fits narrow screens when reading and editing', async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 700 });
  await library(page);
  const header = page.locator('[data-knowledge-reader] header');
  await expect(header.getByText('board.pdf')).toBeVisible();
  for (const name of [
    'Parsed text',
    'Edit',
    'Markdown source',
    'Insert image',
    'Cancel',
  ]) {
    const button = header.getByRole('button', { name, exact: true });
    await expect(button).toBeInViewport({ ratio: 1 });
    expect(
      await header.evaluate((el) => el.scrollWidth <= el.clientWidth),
    ).toBe(true);
    if (name !== 'Insert image') await button.click();
  }
});

test('mobile directory shortcuts and title rename recovery', async ({
  page,
}) => {
  await page.setViewportSize({ width: 360, height: 680 });
  const { mutations } = await library(page);
  const open = page.getByRole('button', { name: 'Documents', exact: true });
  await open.click();
  await page.getByRole('button', { name: 'Upload', exact: true }).click();
  await expect(page.locator('#file-upload')).toBeFocused();
  await page.keyboard.press('Escape');
  await open.click();
  await page.getByRole('button', { name: 'New document' }).click();
  const title = page.getByRole('textbox', { name: 'Document title' });
  await expect(title).toBeFocused();
  await title.fill('Mobile');
  await chooseAction(page, 'Save');
  const h = page.locator('article .kb-title');
  await expect(h).toHaveText('Mobile');
  await h.click();
  await title.fill('Mobile 2');
  await page.route(
    base + '/files/new',
    (route) =>
      route.fulfill({ status: 400, json: { code: 400, msg: 'Rename failed' } }),
    { times: 1 },
  );
  await title.press('Enter');
  await expect(page.getByText('Rename failed')).toBeVisible();
  await expect(title).toHaveValue('Mobile 2');
  await title.fill('Mobile 3');
  await title.press('ControlOrMeta+s');
  await expect(h).toHaveText('Mobile 3');
  await page.locator('article .kb-canvas').click();
  await expect(
    page.getByRole('textbox', { name: 'Document content' }),
  ).toBeFocused();
  expect(mutations).toEqual(['create', 'rename']);
});
