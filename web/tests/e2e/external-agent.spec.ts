import { expect, test } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

test('the assistant copies a scoped connection prompt without sending a message or creating a key', async ({
  page,
  context,
}) => {
  await context.grantPermissions(['clipboard-write', 'clipboard-read']);
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
  });
  const writes: string[] = [];
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname;
    if (
      request.method() === 'POST' &&
      /\/api\/v1\/(apikeys|assistant\/conversations)/.test(path)
    )
      writes.push(path);
  });
  await page.goto('/home/bots?example=private-value');
  const panel = page.getByRole('dialog', { name: 'Workspace assistant' });
  const title = 'Let another agent manage LangBot';
  await panel.getByRole('textbox').fill('Keep my draft');
  await panel.getByRole('button', { name: title }).click();
  const prompt = page.getByRole('dialog', { name: title });
  const text = await prompt.getByRole('textbox').inputValue();
  const origin = new URL(page.url()).origin;
  expect(text).toContain(origin + '/mcp');
  expect(text).toContain('lbctl --endpoint ' + origin + ' whoami');
  expect(text).toContain('LANGBOT_API_KEY');
  expect(text).not.toMatch(/private-value|playwright-token|lbk_/);
  await prompt.getByRole('button', { name: 'Copy prompt' }).click();
  await expect(prompt.getByRole('button', { name: 'Copied' })).toBeVisible();
  const clipboard = await page.evaluate(() => navigator.clipboard.readText());
  expect(clipboard.replaceAll('\r\n', '\n')).toBe(text);
  await prompt.getByRole('button', { name: 'API Integration' }).click();
  await expect(
    page.getByRole('button', { name: 'Create API Key' }),
  ).toBeVisible();
  await expect(prompt).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(panel.getByRole('textbox')).toHaveValue('Keep my draft');
  expect(writes).toEqual([]);
});

test('a mobile user with no model or API key permissions can select the prompt manually', async ({
  page,
}) => {
  const ws = makeWorkspaceEntry('limited', 'Limited', 'local');
  ws.permissions = ['runtime.operate', 'workspace.view', 'resource.view'];
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
    language: 'zh-Hans',
    workspaces: [ws],
  });
  await page.route('**/api/v1/provider/models/llm', (route) =>
    route.fulfill({ json: { code: 0, data: { models: [] } } }),
  );
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', { value: undefined });
    document.execCommand = () => false;
  });
  await page.setViewportSize({ width: 320, height: 640 });
  await page.goto('/home/bots');
  await page.getByRole('button', { name: '询问助手' }).click();
  const title = '让其他的 Agent 操作 LangBot';
  const starter = page.getByRole('button', { name: title });
  await starter.click();
  const prompt = page.getByRole('dialog', { name: title });
  await expect(prompt.getByRole('button', { name: 'API 集成' })).toHaveCount(0);
  await prompt.getByRole('button', { name: '复制提示词' }).click();
  await expect(prompt.getByRole('alert')).toBeVisible();
  expect(
    await prompt
      .getByRole('textbox')
      .evaluate(
        (el: HTMLTextAreaElement) =>
          el.selectionStart === 0 && el.selectionEnd === el.value.length,
      ),
  ).toBe(true);
  await page.keyboard.press('Escape');
  await expect(starter).toBeVisible();
});
