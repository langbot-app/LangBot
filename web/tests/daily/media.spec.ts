import { createHash } from 'node:crypto';
import { expect, test, type Page } from '@playwright/test';
import { api, apiUrl, openApp, pipelineId, restartCore, token } from './stack';

const chat = (page: Page) =>
  page.getByPlaceholder('Send Private Chat message...');
const picker = (page: Page) =>
  page.locator('[data-debug-composer] input[type="file"]');
const preview = '[data-debug-chat-attachment-preview]';
const rendered = '[data-debug-chat-message-image]';
const history = (id: string) => `/api/v1/pipelines/${id}/ws/messages/person`;

function image(color: number) {
  // Two valid 1x1 GIFs can have the same name and different palette bytes.
  const buffer = Buffer.from(
    'R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7',
    'base64',
  );
  buffer[13] = color;
  return { name: 'sample.gif', mimeType: 'image/gif', buffer };
}

async function editor(page: Page) {
  const { uuid } = await api(
    page.request,
    'POST',
    `/api/v1/pipelines/${pipelineId}/copy`,
    {},
  );
  await openApp(page, `/home/pipelines?id=${uuid}`);
  await expect(chat(page)).toBeEnabled({ timeout: 20000 });
  return uuid as string;
}

async function send(page: Page, text: string) {
  await chat(page).fill(text);
  await chat(page).press('Enter');
  await expect(
    page.getByText(`e2e echo: ${text}[attachment att-1: image]`, {
      exact: true,
    }),
  ).toBeVisible({ timeout: 20000 });
}

async function verifyImage(
  page: Page,
  id: string,
  text: string,
  expected: Buffer,
) {
  const { messages } = await api(page.request, 'GET', history(id));
  expect(messages).toMatchObject([
    {
      role: 'user',
      message_chain: [
        { type: 'Plain', text },
        { type: 'Image', base64: '' },
      ],
    },
    { role: 'assistant' },
  ]);
  const key = messages[0].message_chain[1].path;
  const file = await page.request.get(apiUrl + '/api/v1/files/image/' + key, {
    headers: { Authorization: `Bearer ${token}` },
  });
  expect(file.ok()).toBeTruthy();
  expect(await file.body()).toEqual(expected);
  await page.reload();
  const picture = page.locator(rendered);
  await expect(picture).toHaveCount(1);
  await expect(picture).toHaveJSProperty('naturalWidth', 1);
  await expect(page.locator(preview)).toHaveCount(0);
  return key;
}

test('two tabs sending identically named images keep separate bytes and histories', async ({
  page,
  context,
}) => {
  const other = await context.newPage();
  const [left, right] = await Promise.all([editor(page), editor(other)]);
  expect(left).not.toBe(right);
  const ids = [left, right];
  const keys = await Promise.all(
    [page, other].map(async (tab, i) => {
      const attachment = image(i * 255);
      const caption = 'desk-' + i;
      await picker(tab).setInputFiles(attachment);
      await send(tab, caption);
      return verifyImage(tab, ids[i], caption, attachment.buffer);
    }),
  );
  expect(keys[0]).not.toBe(keys[1]);
});

test('a removed attachment stays gone when the same file is selected again', async ({
  page,
}) => {
  const id = await editor(page);
  const keep = image(75);
  const input = picker(page);
  await input.setInputFiles(keep);
  await page.getByRole('button', { name: '×', exact: true }).click();
  await expect(page.locator(preview)).toHaveCount(0);
  await input.setInputFiles(keep);
  await send(page, 'reselected');
  await verifyImage(page, id, 'reselected', keep.buffer);
});

test('removing a document from a mixed draft uploads only the retained picture', async ({
  page,
}) => {
  const id = await editor(page);
  const pic = image(99);
  const name = 'review-notes.txt';
  const uploads: string[] = [];
  page.on('request', (r) => {
    if (r.method() === 'POST' && r.url().includes('/api/v1/files/'))
      uploads.push(new URL(r.url()).pathname);
  });
  await picker(page).setInputFiles([
    { name, mimeType: 'text/plain', buffer: Buffer.from('daily brief') },
    pic,
  ]);
  await expect(page.getByText(name, { exact: true })).toBeVisible();
  await page.getByRole('button', { name: '×', exact: true }).first().click();
  await expect(page.getByText(name, { exact: true })).toHaveCount(0);
  await send(page, 'remaining');
  await verifyImage(page, id, 'remaining', pic.buffer);
  expect(uploads).toEqual(['/api/v1/files/images']);
});

// A silent 8 kHz mono PCM sample, using the same upload path as a document.
const wav = Buffer.from(
  'UklGRiYAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQIAAACAgA==',
  'base64',
);

for (const item of [
  {
    type: 'File',
    name: 'review-notes.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from('daily brief'),
    label: 'file review-notes.txt',
    display: 'review-notes.txt',
  },
  {
    type: 'Voice',
    name: 'recording.wav',
    mimeType: 'audio/wav',
    buffer: wav,
    label: 'voice',
    display: '[Voice]',
  },
]) {
  test(`debug chat delivers a ${item.type} attachment and reloads its history once`, async ({
    page,
    request,
  }) => {
    const id = await editor(page);
    const input = chat(page);
    const { name, mimeType, buffer } = item;
    await picker(page).setInputFiles({ name, mimeType, buffer });
    await expect(page.getByText(name, { exact: true })).toBeVisible();
    const upload = page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' &&
        r.url().endsWith('/api/v1/files/documents'),
    );
    const text = 'media probe ' + item.type;
    await input.fill(text);
    await input.press('Enter');
    const response = await upload;
    expect(response.ok()).toBeTruthy();
    const { code, data } = await response.json();
    expect(code).toBe(0);
    expect(data.file_id).toBeTruthy();
    // Compare the bytes read inside the installed Runner with the file
    // selected in Chromium. A matching metadata marker alone is insufficient.
    const digest = createHash('sha256').update(buffer).digest('hex');
    const result = `e2e echo: ${text}[attachment att-1: ${item.label}] sha256=${digest}`;
    await expect(page.getByText(result, { exact: true })).toBeVisible({
      timeout: 20000,
    });
    await page.reload();
    await expect(page.locator('.user-message-bubble')).toContainText(
      item.display,
    );
    const { messages } = await api(request, 'GET', history(id));
    expect(messages).toMatchObject([
      {
        role: 'user',
        message_chain: [
          { type: 'Plain', text },
          {
            type: item.type,
            ...(item.type === 'File' ? { name } : {}),
            base64: '',
            path: '',
          },
        ],
      },
      { role: 'assistant' },
    ]);
  });
}

test('an unsent picture survives Core restart and is sent exactly once after reconnect', async ({
  page,
}) => {
  const id = await editor(page);
  const draft = image(117);
  await picker(page).setInputFiles(draft);
  await chat(page).fill('draft');
  await expect(page.locator(preview)).toBeVisible();
  await restartCore();
  await expect(chat(page)).toBeEnabled({ timeout: 30000 });
  await expect(chat(page)).toHaveValue('draft');
  await expect(page.locator(preview)).toBeVisible();
  await chat(page).press('Enter');
  await expect(
    page.getByText('e2e echo: draft[attachment att-1: image]', { exact: true }),
  ).toBeVisible({
    timeout: 20000,
  });
  await verifyImage(page, id, 'draft', draft.buffer);
});
