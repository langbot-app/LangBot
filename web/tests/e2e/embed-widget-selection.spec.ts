import { expect, test, type Page } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';

const widget = fs
  .readFileSync(
    path.resolve('../src/langbot/templates/embed/widget.js'),
    'utf8',
  )
  .replaceAll('__LANGBOT_BASE_URL__', 'https://widget.test')
  .replaceAll('__LANGBOT_BOT_UUID__', 'bot')
  .replaceAll('__LANGBOT_LOCALE__', 'en_US');

async function embed(page: Page, enabled: boolean) {
  const frames: string[] = [];
  await page.routeWebSocket('**/api/v1/embed/**', (socket) => {
    socket.onMessage((data) => {
      const frame = JSON.parse(data.toString());
      if (frame.type === 'authenticate') {
        socket.send(JSON.stringify({ type: 'connected', connection_id: '1' }));
      }
      if (frame.type === 'message') frames.push(frame.message[0].text);
    });
  });
  await page.route('https://widget.test/**', (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith('/widget.js')) {
      return route.fulfill({
        contentType: 'application/javascript',
        body: widget,
      });
    }
    if (url.pathname !== '/') return route.fulfill({ json: {} });
    return route.fulfill({
      contentType: 'text/html',
      body: `<!doctype html><p>First line<br>Second &lt;line&gt;</p>
        <div contenteditable>Private note</div>
        <textarea>Private draft</textarea>
        <span style="float:right">End</span>
        <script ${enabled ? 'data-ask-selection="true"' : ''}
          src="/api/v1/embed/bot/widget.js"></script>`,
    });
  });
  await page.goto('https://widget.test/');
  await expect(page.locator('#langbot-widget-root')).toBeAttached();
  return frames;
}

test('page selections are ignored by default', async ({ page }) => {
  await embed(page, false);
  await page.locator('p').selectText();
  await expect(page.locator('.lb-ask-selection')).toHaveCount(0);
  await expect(page.locator('.lb-panel')).not.toHaveClass(/lb-visible/);
});

test('ask about a selection keeps the draft and sends only on request', async ({
  page,
}) => {
  const frames = await embed(page, true);
  const ask = page.getByRole('button', { name: 'Ask about this' });
  const input = page.locator('.lb-input');
  await page.locator('p').selectText();
  await expect(ask).toBeInViewport({ ratio: 1 });
  await expect(page.locator('.lb-panel')).not.toHaveClass(/lb-visible/);
  await ask.click();
  await expect(ask).toBeHidden();
  await expect(input).toBeFocused();
  const quote = '> First line\n> Second <line>\n\n';
  await expect(input).toHaveValue(quote);
  await expect(page.locator('.lb-send-btn')).toBeEnabled();
  expect(frames).toEqual([]);

  await input.fill('What does this mean?');
  await page.locator('p').selectText();
  await ask.press('Enter');
  const message = quote + 'What does this mean?';
  await expect(input).toHaveValue(message);
  await page.locator('.lb-send-btn').click();
  await expect.poll(() => frames).toEqual([message]);
  await expect(page.locator('.lb-msg-user .lb-msg-bubble')).toHaveText(message);
});

test('ignores editors, selections across them and the widget', async ({
  page,
}) => {
  await embed(page, true);
  const ask = page.locator('.lb-ask-selection');
  for (const selector of [
    '[contenteditable]',
    'body > textarea',
    '.lb-header-title',
  ]) {
    await page.locator('p').selectText();
    await expect(ask).toBeVisible();
    await page.locator(selector).selectText();
    await expect(ask).toBeHidden();
  }
  await page.locator('p').selectText();
  await expect(ask).toBeVisible();
  // Selecting across an editor must not include its text in a question.
  await page.evaluate(() => {
    const range = document.createRange();
    range.setStartBefore(document.querySelector('p')!);
    range.setEndAfter(document.querySelector('body > span')!);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
  });
  await expect(ask).toBeHidden();
});

test('keeps the action on screen and dismisses it on Escape', async ({
  page,
}) => {
  await page.setViewportSize({ width: 360, height: 640 });
  await embed(page, true);
  const ask = page.locator('.lb-ask-selection');
  await page.locator('body > span').selectText();
  await expect(ask).toBeInViewport({ ratio: 1 });
  await page.keyboard.press('Escape');
  await expect(ask).toBeHidden();
});
