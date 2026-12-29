import { defineConfig, devices } from '@playwright/test';

const port = process.env.LANGBOT_RUNNER_WEB_PORT;
if (!port || !process.env.LANGBOT_RUNNER_API_URL) {
  throw new Error(
    'Run through tests/e2e/test_runner_plugin_runtime.py with its isolated backend and SDK runtime',
  );
}

const daily = process.env.LANGBOT_DAILY_PUBLIC === '1';

const suite = process.env.LANGBOT_BROWSER_SUITE ?? 'public-journeys';

export default defineConfig({
  forbidOnly: true,
  testDir: daily ? './tests/daily' : './tests/e2e',
  testMatch: daily ? `${suite}.spec.ts` : 'runner-real-runtime.spec.ts',
  workers: 1,
  retries: 0,
  timeout: daily ? 360_000 : 120_000,
  reporter: 'list',
  outputDir: process.env.LANGBOT_RUNNER_BROWSER_OUTPUT,
  use: {
    actionTimeout: daily ? 15_000 : 0,
    // The sidebar can fetch public release notes even with Core telemetry off.
    // Keep Chromium on the local application, Runtime and loopback peers.
    launchOptions: {
      args: [
        '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost',
      ],
    },
    // Passkeys need a stable relying party name shared with Core.
    baseURL: `http://${suite === 'accounts' ? 'localhost' : '127.0.0.1'}:${port}`,
    trace: daily ? 'off' : 'retain-on-failure',
    ...devices['Desktop Chrome'],
  },
  webServer: {
    command: `node node_modules/vite/bin/vite.js preview --host 127.0.0.1 --port ${port} --strictPort`,
    url: `http://127.0.0.1:${port}`,
    reuseExistingServer: false,
    timeout: 60_000,
    env: { VITE_API_PROXY_TARGET: process.env.LANGBOT_RUNNER_API_URL },
  },
});
