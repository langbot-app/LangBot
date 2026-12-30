import { expect, test } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

test('debug chat identifies failed attachments and sends only successful uploads', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const sent: unknown[] = [];
  await page.routeWebSocket('**/api/v1/pipelines/**/ws/connect**', (ws) => {
    ws.onMessage((raw) => {
      const frame = JSON.parse(String(raw));
      if (frame.type === 'authenticate') {
        ws.send(JSON.stringify({ type: 'connected', session_type: 'person' }));
      } else if (frame.type === 'message') {
        sent.push(frame.message);
      }
    });
  });
  const reason =
    'File size exceeds 10MB limit. Please split large files into smaller parts.';
  let uploads = 0;
  await page.route('**/api/v1/files/documents', (route) => {
    uploads++;
    if (uploads === 1)
      return route.fulfill({ status: 400, json: { code: 400, msg: reason } });
    if (uploads === 2)
      return route.fulfill({
        status: 500,
        json: { code: 500, msg: 'internal details' },
      });
    return route.fulfill({
      json: { code: 0, data: { file_id: 'key-' + uploads } },
    });
  });

  await page.goto('/home/pipelines?id=pipeline-workbench&tab=config');
  const debug = page.getByRole('region', { name: 'Debug Chat' });
  await expect(debug.getByText('Connected', { exact: true })).toBeVisible();
  const picker = debug.locator('input[type="file"]');
  const send = debug.getByRole('button', { name: 'Send', exact: true });
  const attachment = {
    name: 'large.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from('doc'),
  };
  await picker.setInputFiles([
    attachment,
    { name: 'clip.wav', mimeType: 'audio/wav', buffer: Buffer.from('audio') },
    { ...attachment, name: 'ok.txt' },
  ]);
  await send.click();
  const alerts = page.locator('[data-sonner-toast]');
  const rejected = alerts.filter({ hasText: 'large.txt' });
  await expect(rejected).toContainText('File upload failed');
  await expect(rejected).toContainText(reason);
  await expect(alerts.filter({ hasText: 'clip.wav' })).toContainText(
    'Voice upload failed',
  );
  await expect(page.getByText('Image upload failed')).toHaveCount(0);
  await expect(page.getByText(/internal details/)).toHaveCount(0);
  await expect
    .poll(() => sent)
    .toEqual([[{ type: 'File', path: 'key-3', name: 'ok.txt' }]]);

  await page.route('**/api/v1/files/images', (route) => route.abort());
  await picker.setInputFiles({
    name: 'offline.png',
    mimeType: 'image/png',
    buffer: Buffer.from('image'),
  });
  await send.click();
  await expect(alerts.filter({ hasText: 'offline.png' })).toContainText(
    'Image upload failed',
  );

  // The failed image alone must not create an empty turn before the retry.
  await picker.setInputFiles(attachment);
  await send.click();
  await expect
    .poll(() => sent[1])
    .toEqual([{ type: 'File', path: 'key-4', name: 'large.txt' }]);

  // An intermediary may reject the request before Core can return a reason.
  await page.route('**/api/v1/files/documents', (route) =>
    route.fulfill({ status: 413 }),
  );
  await picker.setInputFiles({ ...attachment, name: 'limit.txt' });
  const input = debug.locator('textarea');
  await input.fill('Keep this text');
  await send.click();
  await expect(alerts.filter({ hasText: 'limit.txt' })).toContainText(
    'Attachment exceeds the size limit',
  );
  await expect
    .poll(() => sent[2])
    .toEqual([{ type: 'Plain', text: 'Keep this text' }]);
});
