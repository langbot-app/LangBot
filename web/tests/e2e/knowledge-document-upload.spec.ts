import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

const spreadsheetMime =
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';

async function openDocuments(
  page: Page,
  capabilities: string[],
  parserTypes: string[],
) {
  await installLangBotApiMocks(page, {
    authenticated: true,
    language: 'en-US',
  });
  const base = {
    uuid: 'files',
    name: 'Files',
    knowledge_engine: { name: { en_US: 'Local engine' }, capabilities },
  };
  const parser = {
    plugin_id: 'qa/documents',
    name: { en_US: 'Document parser' },
    supported_mime_types: parserTypes,
  };
  const requests: (string | null)[] = [];
  const uploads: unknown[] = [];
  let fileUploads = 0;
  await page.route('**/api/v1/knowledge/bases/files', (route) =>
    route.fulfill({ json: { code: 0, data: { base } } }),
  );
  await page.route('**/api/v1/knowledge/parsers*', (route) => {
    const type = new URL(route.request().url()).searchParams.get('mime_type');
    requests.push(type);
    const parsers =
      parserTypes.length && (!type || parserTypes.includes(type))
        ? [parser]
        : [];
    return route.fulfill({ json: { code: 0, data: { parsers } } });
  });
  await page.route('**/api/v1/files/documents', (route) => {
    fileUploads++;
    return route.fulfill({
      json: { code: 0, data: { file_id: 'stored-file' } },
    });
  });
  await page.route('**/api/v1/knowledge/bases/files/files', (route) => {
    if (route.request().method() === 'POST')
      uploads.push(route.request().postDataJSON());
    return route.fulfill({ json: { code: 0, data: { files: [] } } });
  });
  await page.goto('/home/knowledge?id=files');
  await page.getByRole('tab', { name: 'Documents' }).click();
  await expect.poll(() => requests.includes(null)).toBe(true);
  return { requests, uploads, fileUploads: () => fileUploads };
}

async function dropFile(page: Page, name: string, type = '') {
  await page.locator('label[for=file-upload]').evaluate(
    (label, args) => {
      const transfer = new DataTransfer();
      transfer.items.add(new File(['fixture'], args.name, { type: args.type }));
      label.dispatchEvent(
        new DragEvent('drop', {
          bubbles: true,
          cancelable: true,
          dataTransfer: transfer,
        }),
      );
    },
    { name, type },
  );
}

for (const canParse of [true, false]) {
  test(`the picker defaults to the workbook parser with engine parsing ${canParse}`, async ({
    page,
  }) => {
    const capabilities = canParse
      ? ['doc_ingestion', 'doc_parsing']
      : ['doc_ingestion'];
    const { requests, uploads } = await openDocuments(page, capabilities, [
      spreadsheetMime,
    ]);
    const input = page.locator('input[type=file]');
    await expect(input).toHaveAttribute('accept', /\.xlsx/);
    if (canParse) await expect(input).toHaveAttribute('accept', /\.pdf/);
    else await expect(input).not.toHaveAttribute('accept', /\.pdf/);
    await expect(
      page.getByText(/Supported file formats include/),
    ).toContainText('.xlsx');
    const picker = page.waitForEvent('filechooser');
    await page.locator('label[for=file-upload]').click();
    await (
      await picker
    ).setFiles({
      name: 'WORKBOOK.XLSX',
      mimeType: spreadsheetMime,
      buffer: Buffer.from('fixture'),
    });
    await expect(page.getByRole('combobox')).toContainText('Document parser');
    await page.getByRole('combobox').click();
    await expect(page.getByRole('option')).toHaveCount(1);
    await page.keyboard.press('Escape');
    await page.getByRole('button', { name: 'Upload', exact: true }).click();
    await expect
      .poll(() => uploads)
      .toEqual([{ file_id: 'stored-file', parser_plugin_id: 'qa/documents' }]);
    expect(requests).toContain(spreadsheetMime);
  });
}

test('files without a matching parser are blocked before uploading', async ({
  page,
}) => {
  const { requests, uploads, fileUploads } = await openDocuments(
    page,
    ['doc_ingestion', 'doc_parsing'],
    ['text/markdown'],
  );
  const input = page.locator('input[type=file]');
  await expect(input).not.toHaveAttribute('accept', /\.xlsx/);
  for (const name of ['unknown.xlsx', 'program.exe', 'unknown.oddformat']) {
    await dropFile(page, name);
    await expect(
      page.getByText(/No parser supports this file type/),
    ).toBeVisible();
    await expect(
      page.getByRole('button', { name: 'Upload', exact: true }),
    ).toHaveCount(0);
    await page.getByRole('button', { name: 'Cancel' }).click();
  }
  expect(requests).toContain(spreadsheetMime);
  expect(fileUploads()).toBe(0);
  expect(uploads).toEqual([]);
});

test('empty browser MIME uses the extension and preserves native document parsing', async ({
  page,
}) => {
  const { requests, uploads } = await openDocuments(
    page,
    ['doc_ingestion', 'doc_parsing'],
    [spreadsheetMime, 'text/markdown'],
  );
  await dropFile(page, 'report.XLSX');
  await expect(page.getByRole('combobox')).toContainText('Document parser');
  await page.getByRole('button', { name: 'Cancel' }).click();
  await dropFile(page, 'readme.MD');
  await expect(page.getByRole('combobox')).toContainText('Local engine');
  await page.getByRole('button', { name: 'Upload', exact: true }).click();
  await expect.poll(() => uploads).toEqual([{ file_id: 'stored-file' }]);
  await dropFile(page, 'ordinary.pdf', 'application/pdf');
  await expect
    .poll(() => uploads)
    .toEqual([{ file_id: 'stored-file' }, { file_id: 'stored-file' }]);
  expect(requests).toEqual(
    expect.arrayContaining([
      spreadsheetMime,
      'text/markdown',
      'application/pdf',
    ]),
  );
});
