import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';

const { chromium } = createRequire(import.meta.url)(process.env.HARNESS_PLAYWRIGHT_MODULE ?? 'playwright-core');
const { origin, email, password, workspace, probe, scenario, codes } = JSON.parse(process.env.HARNESS_DIRECT_TEST);
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_BIN });
async function run() {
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
  if (scenario === 'no-auth') {
    await page.getByRole('alert').filter({ hasText: 'This instance supports neither password sign-in nor LangBot Space authorization.' }).waitFor();
    assert.equal(await page.getByRole('button', { name: 'Sign in and list workspaces' }).count(), 0);
    assert.equal(await page.getByRole('button', { name: 'Authorize with Space' }).count(), 0);
    console.log('direct-browser no-auth: showed an error and offered no sign-in action');
    return;
  }
  if (scenario === 'space-fixture') {
    await page.context().route(url => url.origin === 'https://space.langbot.app', route =>
      route.fulfill({ contentType: 'text/html', body: '<!doctype html><title>Space login fixture</title>' }));
    await page.getByRole('button', { name: 'Authorize with Space' }).click();
    const popupEvent = page.waitForEvent('popup');
    await page.getByRole('link', { name: 'Open browser authorization' }).click();
    const popup = await popupEvent;
    const login = new URL(popup.url());
    assert.equal(login.origin, 'https://space.langbot.app');
    assert.equal(login.searchParams.get('code_contract'), 'redirect-v1');
    const callback = new URL(login.searchParams.get('redirect_uri'));
    assert.equal(callback.href, `${origin}/auth/space/callback`);
    callback.searchParams.set('state', login.searchParams.get('state'));
    callback.searchParams.set('code', 'v4_' + 'a'.repeat(64));
    await popup.goto(callback.href);
    assert.equal(await popup.evaluate(async () => (await fetch('/api/v1/harness/space/callback', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ state: new URL(location.href).searchParams.get('state'), code: 'v4_' + 'a'.repeat(64) }),
    })).status), 200);
    await popup.close();
  } else {
    await page.getByLabel('Email').fill(email);
    assert.equal(await page.getByRole('button', { name: 'Authorize with Space' }).count(), Number(scenario === 'password-with-space'));
    await page.locator('#direct-password').fill(password);
    async function signIn() {
      const [response] = await Promise.all([
        page.waitForResponse(res => new URL(res.url()).pathname === '/api/v1/harness/instance/password-enrollment', { timeout: 8000 }),
        page.getByRole('button', { name: 'Sign in and list workspaces' }).click(),
      ]);
      return response;
    }
    if (scenario === 'totp-retry') {
      const challenge = await signIn();
      assert.equal(challenge.status(), 401);
      assert.equal((await challenge.json()).code, 'totp_required');
      const input = page.locator('#direct-totp');
      await input.fill(codes.invalid);
      const rejected = await signIn();
      assert.equal(rejected.status(), 401);
      assert.equal((await rejected.json()).code, 'totp_invalid_code');
      await page.getByRole('alert').filter({ hasText: 'That authenticator code was not accepted.' }).waitFor();
      assert.ok(await page.locator('#direct-email').inputValue() === email, 'email was not retained');
      assert.ok(await page.locator('#direct-password').inputValue() === password, 'password was not retained');
      assert.ok(await input.inputValue() === codes.invalid, 'authenticator input was not retained');
      await input.fill(codes.valid);
    }
    assert.equal((await signIn()).status(), 200);
  }
  const select = page.locator('#first-workspace');
  await select.waitFor();
  assert.deepEqual(await select.locator('option').evaluateAll(options => options.map(option => option.value)), ['', workspace]);
  assert.equal(await page.getByRole('button', { name: 'Connect workspace' }).isDisabled(), true);
  await select.selectOption(workspace);
  await screenshot(`${scenario}-workspace-list`);
  const revoke = scenario === 'revoked' || scenario === 'totp-retry';
  if (scenario === 'totp-retry') {
    assert.equal(await page.locator('#direct-email, #direct-password, #direct-totp').count(), 0);
  }
  if (revoke) {
    const status = await page.evaluate(async key => (await fetch('/_test/revoke', {
      method: 'POST', headers: { Authorization: `Bearer ${key}` },
    })).status, probe);
    assert.equal(status, 200);
  }
  const rpc = page.waitForResponse(res => new URL(res.url()).pathname === '/api/v1/harness/rpc');
  await page.getByRole('button', { name: 'Connect workspace' }).click();
  assert.equal((await rpc).status(), 200);
  if (revoke) {
    await page.getByRole('alert').filter({ hasText: 'Could not connect to this workspace.' }).waitFor();
    if (scenario === 'totp-retry') {
      assert.ok(await page.locator('#direct-email').inputValue() === '', 'email survived workspace selection');
      assert.ok(await page.locator('#direct-password').inputValue() === '', 'password survived workspace selection');
      assert.equal(await page.locator('#direct-totp').count(), 0);
      console.log('direct-browser totp-retry: wrong code retained fields, corrected code listed workspaces, returning to sign-in left a clean form');
    } else {
      await screenshot('workspace-revoked');
    }
  } else {
    await page.getByText(`${origin} has been bound to your account.`, { exact: true }).waitFor();
    await page.getByRole('button', { name: 'Refresh session' }).click();
    await page.getByText('Encrypted session refreshed and ready.', { exact: true }).waitFor();
    await screenshot(`${scenario}-bound`);
    if (scenario === 'first-chat') {
      const sockets = [];
      page.on('websocket', socket => sockets.push(new URL(socket.url())));
      await page.getByRole('button', { name: 'Workspace & processor' }).click();
      const processor = page.getByLabel('Processor', { exact: true });
      await processor.getByRole('option', { name: 'Fixture Agent', exact: true }).waitFor({ state: 'attached' });
      assert.deepEqual(await processor.locator('option').evaluateAll(options => options.map(option => option.value)), ['', 'first-chat-agent']);
      await processor.selectOption('first-chat-agent');
      await page.getByLabel('Message', { exact: true }).fill('ping from Harness Web');
      await page.getByRole('button', { name: 'Send', exact: true }).click();
      const transcript = page.getByRole('list', { name: 'Chat transcript' });
      const reply = transcript.getByText('pong from the Harness chat fixture', { exact: true });
      await reply.waitFor({ timeout: 8000 });
      assert.equal(await transcript.getByRole('listitem').count(), 2);
      assert.ok(sockets.some(url => url.protocol === 'wss:' && url.host === new URL(origin).host && url.pathname === '/api/v1/harness/ws'));
      console.log(`direct-browser first-chat: ${await reply.textContent()}`);
      await screenshot('first-chat-reply');
    }
  }
  console.log(`direct-browser ${scenario}: verified HTTPS, listed authorized workspace, encrypted selection ${revoke ? 'denied' : 'succeeded'}`);
}
try { await run(); } finally { await browser.close(); }
