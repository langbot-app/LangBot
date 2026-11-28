import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';

const { chromium } = createRequire(import.meta.url)(process.env.HARNESS_PLAYWRIGHT_MODULE ?? 'playwright-core');
const { origin, email, password, workspace, probe, scenario } = JSON.parse(process.env.HARNESS_DIRECT_TEST);
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_BIN });
try {
  const page = await browser.newPage({ locale: 'en-US', reducedMotion: scenario === 'revoked' ? 'reduce' : 'no-preference' });
  async function screenshot(name) {
    const dir = process.env.HARNESS_SCREENSHOTS;
    if (!dir) return;
    await mkdir(dir, { recursive: true });
    await page.screenshot({ path: join(dir, `direct-${name}.png`) });
  }
  await page.goto(origin);
  await page.getByRole('button', { name: 'Self-hosted' }).click();
  assert.equal(await page.locator('textarea').count(), 0);
  await page.getByLabel('LangBot instance address').fill(origin);
  await page.getByRole('button', { name: 'Verify address' }).click();
  await page.getByLabel('Email').fill(email);
  await page.locator('#direct-password').fill(password);
  await page.getByRole('button', { name: 'Sign in and list workspaces' }).click();
  const select = page.locator('#first-workspace');
  await select.waitFor();
  assert.deepEqual(await select.locator('option').evaluateAll(options => options.map(option => option.value)), ['', workspace]);
  assert.equal(await page.getByRole('button', { name: 'Connect workspace' }).isDisabled(), true);
  await select.selectOption(workspace);
  await screenshot('workspace-list');
  if (scenario === 'revoked') {
    const response = await page.request.post(`${origin}/_test/revoke`, { headers: { Authorization: `Bearer ${probe}` } });
    assert.equal(response.status(), 200);
  }
  const rpc = page.waitForResponse(res => new URL(res.url()).pathname === '/api/v1/harness/rpc');
  await page.getByRole('button', { name: 'Connect workspace' }).click();
  assert.equal((await rpc).status(), 200);
  if (scenario === 'revoked') {
    await page.getByRole('alert').filter({ hasText: 'Could not connect to this workspace.' }).waitFor();
    await screenshot('workspace-revoked');
  } else {
    await page.getByText(`${origin} has been bound to your account.`, { exact: true }).waitFor();
    await screenshot('bound');
  }
  console.log(`direct-browser ${scenario}: verified HTTPS, listed authorized workspace, encrypted selection ${scenario === 'revoked' ? 'denied' : 'succeeded'}`);
} finally { await browser.close(); }
