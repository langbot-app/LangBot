import { expect, type APIRequestContext, type Page } from '@playwright/test';
import { writeFile } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import path from 'node:path';
import { openRunnerPage } from '../runner-onboarding';

export const token = process.env.LANGBOT_RUNNER_TOKEN!;
export const apiUrl = process.env.LANGBOT_RUNNER_API_URL!;
export const pipelineId = process.env.LANGBOT_RUNNER_PIPELINE_ID!;

export async function openApp(page: Page, initialPath: string) {
  return openRunnerPage(page, token, initialPath);
}

export async function extensionFileChooser(page: Page) {
  await openApp(page, '/home/add-extension');
  await page.getByRole('button', { name: 'Manual Add', exact: true }).click();
  const [chooser] = await Promise.all([
    page.waitForEvent('filechooser'),
    page.getByText('Drag & drop or click to upload', { exact: true }).click(),
  ]);
  return chooser;
}

export async function api(
  request: APIRequestContext,
  method: string,
  endpoint: string,
  data?: unknown,
) {
  const result = await request.fetch(apiUrl + endpoint, {
    method,
    data,
    headers: { Authorization: `Bearer ${token}` },
  });
  expect(result.status(), `${method} ${endpoint}`).toBeGreaterThanOrEqual(200);
  expect(result.status(), `${method} ${endpoint}`).toBeLessThan(300);
  const payload = await result.json();
  expect(payload.code, `${method} ${endpoint}`).toBe(0);
  return payload.data;
}

// Only the pytest owner controls the disposable process. A browser reload
// cannot satisfy this barrier. The original page and client remain alive.
export async function restartCore() {
  const signal = path.join(process.env.LANGBOT_RESTART_DIR!, 'restart');
  await writeFile(signal, '', { flag: 'wx' });
  await expect.poll(() => existsSync(signal), { timeout: 280_000 }).toBe(false);
}

// Hold the owned Core down while the browser attempts a real write.
export async function duringCoreOutage(action: () => Promise<void>) {
  const directory = process.env.LANGBOT_RESTART_DIR!;
  const crash = path.join(directory, 'crash');
  const stopped = path.join(directory, 'stopped');
  await writeFile(crash, '', { flag: 'wx' });
  await expect.poll(() => existsSync(stopped), { timeout: 20_000 }).toBe(true);
  try {
    await action();
  } finally {
    await writeFile(path.join(directory, 'resume'), '', { flag: 'wx' });
    await expect
      .poll(() => existsSync(crash), { timeout: 280_000 })
      .toBe(false);
  }
}
