import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

test.use({ timezoneId: 'Asia/Shanghai' });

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
          artifact_id: uuid === 'new' ? null : 'art-' + uuid,
          status: 'completed',
          document_version:
            uuid !== 'new' && texts[uuid].length === 1 ? 0 : texts[uuid].length,
        })),
      });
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
  const add = page.getByRole('button', { name: 'Add document' });
  await add.click();
  await expect(page.getByRole('menuitem')).toHaveCount(2);
  await page.getByRole('menuitem', { name: 'New document' }).click();
  await page.getByRole('textbox', { name: 'File Name' }).fill('Trips');
  const body = page.getByRole('textbox', { name: 'Document content' });
  await expect(body).toHaveAttribute('contenteditable', 'true');
  await page.getByRole('button', { name: 'Bold', exact: true }).click();
  await page.keyboard.type('Departures');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.locator('article strong')).toHaveText('Departures');
  expect(texts.new).toEqual(['**Departures**']);
  await page.getByRole('button', { name: 'Edit', exact: true }).click();
  await page.getByRole('button', { name: 'Markdown', exact: true }).click();
  await body.fill('# Return trip');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(
    page.getByRole('heading', { name: 'Return trip' }),
  ).toBeVisible();
  await page.getByRole('button', { name: 'Version history' }).click();
  await page
    .getByRole('combobox', { name: 'Version history' })
    .selectOption('1');
  await expect(page.locator('.markdown-body strong')).toHaveText('Departures');
  await page.getByRole('button', { name: 'Restore this version' }).click();
  await expect(page.locator('article strong')).toHaveText('Departures');
  expect(texts.new).toEqual([
    '**Departures**',
    '# Return trip',
    '**Departures**',
  ]);
  expect(mutations).toEqual(['create', 'save', 'restore']);
});

test('preserves source syntax, drafts, and original Markdown across edits', async ({
  page,
}) => {
  const { texts, failSave } = await library(page, 'hybrid');
  await page.getByRole('button', { name: 'links.md', exact: true }).click();
  await page.getByRole('button', { name: 'Edit', exact: true }).click();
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
  await page.getByRole('button', { name: 'Original file' }).click();
  await expect(page.locator('article')).not.toContainText('Changed');
  await page.getByRole('button', { name: 'Document content' }).click();
  await expect(page.locator('article')).toContainText('Changed');
  expect(texts.references[1]).toBe(keep + '\n\nChanged');
});

test('keeps the PDF original and detects stale edits to parsed text', async ({
  page,
}) => {
  const { texts } = await library(page, 'vector');
  await expect(
    page.frameLocator('iframe[title="board.pdf"]').owner(),
  ).toBeVisible();
  await page.getByRole('button', { name: 'Parsed text' }).click();
  await expect(page.locator('article')).toHaveText('Train at 8');
  await page.getByRole('button', { name: 'Edit', exact: true }).click();
  await page.getByRole('button', { name: 'Markdown', exact: true }).click();
  const body = page.getByRole('textbox', { name: 'Document content' });
  await body.fill('Train at 9');
  texts.pdf.push('Train at 10');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.getByText(/A newer version was saved/)).toBeVisible();
  await expect(body).toHaveValue('Train at 9');
  expect(texts.pdf).toEqual(['Train at 8', 'Train at 10']);
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await page.getByRole('button', { name: 'Parsed text' }).click();
  await expect(page.locator('article')).toHaveText('Train at 10');
  await page.getByRole('button', { name: 'Edit', exact: true }).click();
  await page.getByRole('button', { name: 'Markdown', exact: true }).click();
  await body.fill('Train at 11');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.locator('article')).toHaveText('Train at 11');
  await page.getByRole('button', { name: 'Original file' }).click();
  await expect(page.locator('iframe[title="board.pdf"]')).toBeVisible();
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
  await expect(page.getByRole('button', { name: 'Add document' })).toHaveCount(
    0,
  );
  await page.getByRole('button', { name: 'Version history' }).click();
  await expect(
    page.getByRole('combobox', { name: 'Version history' }),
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

test('legacy libraries retain upload and original preview without an editor', async ({
  page,
}) => {
  await library(page, 'legacy');
  await expect(page.locator('iframe[title="board.pdf"]')).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Edit', exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: 'Version history' }),
  ).toHaveCount(0);
  await page.getByRole('button', { name: 'Upload', exact: true }).click();
  await expect(page.getByRole('dialog', { name: 'Upload' })).toBeVisible();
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
    await page.getByRole('button', { name: 'Version history' }).click();
    const versions = page.getByRole('combobox', { name: 'Version history' });
    await expect(versions.locator('option')).toHaveCount(1);
    await expect(versions).toHaveValue('1');
    const localTime = await page.evaluate(() =>
      new Date('2026-12-12T10:00:00Z').toLocaleString('en-US'),
    );
    await expect(versions.locator('option')).toContainText(localTime);
    await expect(page.locator('.markdown-body')).toContainText(content);
    await page.getByRole('button', { name: 'Back', exact: true }).click();
  }
  expect(mutations).toEqual([]);
});
