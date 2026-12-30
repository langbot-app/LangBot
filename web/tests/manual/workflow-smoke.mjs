import { chromium, expect } from '@playwright/test';
import { createServer } from 'vite';

const server = await createServer({
  server: { host: '127.0.0.1', port: 15345, strictPort: true },
});
let browser;
try {
  await server.listen();
  browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium',
    args: ['--no-sandbox'],
  });
  const page = await browser.newPage({
    viewport: { width: 1440, height: 1000 },
  });
  page.on('pageerror', (error) => console.error(error.message));
  await page.addInitScript((token) => {
    localStorage.setItem('token', token);
    localStorage.setItem('userEmail', 'workflow-smoke@example.com');
    localStorage.setItem('langbot_language', 'en-US');
    localStorage.setItem('langbot_sidebar_guide_v1', 'completed');
  }, process.env.WORKFLOW_SMOKE_TOKEN);
  await page.goto(
    `http://127.0.0.1:15345/home/workflows?id=${process.env.WORKFLOW_SMOKE_UUID}`,
  );
  await page
    .getByRole('tab', { name: 'Runs', exact: true })
    .click({ timeout: 60000 });
  const rows = page.getByTestId('workflow-execution-row');
  const detail = page.getByTestId('workflow-execution-detail');
  // The fixture sends two test messages and two accepted bot messages.
  await expect(rows).toHaveCount(4);
  await expect(rows.filter({ hasText: 'Test run' })).toHaveCount(2);
  await expect(rows.filter({ hasText: 'Bot message' })).toHaveCount(2);
  for (const row of (await rows.all()).reverse()) {
    await row.click();
    await expect(row).toHaveAttribute('aria-pressed', 'true');
    await expect(detail.getByText('Steps (4)', { exact: true })).toBeVisible();
    // One run status and four persisted step statuses.
    await expect(detail.getByText('Completed', { exact: true })).toHaveCount(5);
  }
  await expect(detail.getByText('Bot message', { exact: true })).toBeVisible();
  await page.screenshot({
    path: process.env.WORKFLOW_SMOKE_SCREENSHOT,
    fullPage: true,
  });
  // Messages a bot route delivered to the Workflow are named in monitoring.
  await page.goto('http://127.0.0.1:15345/home/monitoring');
  const workflowRows = page.getByTestId('execution-kind-workflow');
  await expect(workflowRows.first()).toBeVisible({ timeout: 60000 });
  await expect(
    page.getByText('Workflow EBA smoke', { exact: true }).first(),
  ).toBeVisible();
  await page.screenshot({
    path: process.env.WORKFLOW_SMOKE_SCREENSHOT.replace(
      /\.png$/,
      '-monitoring.png',
    ),
  });
  console.log(
    'Real WebUI: four completed executions with four steps each, Workflow rows named in monitoring',
  );
} finally {
  await browser?.close();
  await server.close();
}
