import {
  test as base,
  type BrowserContext,
  type Page,
  type Response,
} from '@playwright/test';
import { appendFileSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
export {
  expect,
  type APIRequestContext,
  type Locator,
  type Page,
} from '@playwright/test';

type Inventory = {
  pages: string[];
  http: { method: string; pattern: string; route: string }[];
};

// Keep the scanner's exception window to the synthetic request. Each
// fingerprint may occur once. No global allowlist entry survives the run.
export function recordExpectedLogs(
  start: Date,
  end: Date,
  reason: string,
  patterns: string[],
) {
  const results = process.env.LANGBOT_BROWSER_RESULTS;
  if (!results) return;
  const entries = patterns.map((pattern) =>
    JSON.stringify({
      case: base.info().title,
      pattern,
      max_count: 1,
      reason,
      not_before: start.toISOString(),
      not_after: end.toISOString(),
    }),
  );
  appendFileSync(
    join(results, '..', 'expected-log-anomalies.jsonl'),
    entries.join('\n') + '\n',
  );
}

// Listen on the browser, including extra tabs and separate accounts. The
// standalone APIRequestContext used for setup and verification emits no events here.
export const test = base.extend<{ observeBrowser: void }>({
  observeBrowser: [
    async ({ browser, baseURL }, use, info) => {
      const directory = process.env.LANGBOT_BROWSER_OBSERVATIONS!;
      const inventory: Inventory = JSON.parse(
        readFileSync(directory + '/inventory.json', 'utf8'),
      );
      const api = inventory.http.map((rule) => ({
        ...rule,
        match: new RegExp('^' + rule.pattern + '$'),
      }));
      const origin = new URL(baseURL!).origin;
      const origins = new Set([
        origin,
        new URL(process.env.LANGBOT_RUNNER_API_URL!).origin,
      ]);
      const pages = new Set<string>();
      const responses = new Map<string, Set<number>>();
      let unmatched = 0;
      function watchPage(page: Page) {
        page.on('framenavigated', (frame) => {
          if (frame !== page.mainFrame()) return;
          const url = new URL(frame.url());
          if (url.origin === origin && inventory.pages.includes(url.pathname)) {
            pages.add(url.pathname);
          }
        });
      }
      function observe(response: Response) {
        const url = new URL(response.url());
        if (!origins.has(url.origin) || !url.pathname.startsWith('/api/v1/'))
          return;
        const method = response.request().method();
        const rule = api.find(
          (r) => r.method === method && r.match.test(url.pathname),
        );
        if (!rule) {
          unmatched++;
          return;
        }
        const statuses = responses.get(rule.route) ?? new Set<number>();
        statuses.add(response.status());
        responses.set(rule.route, statuses);
      }
      function watch(context: BrowserContext) {
        context.on('page', watchPage);
        context.on('response', observe);
        context.pages().forEach(watchPage);
      }
      browser.on('context', watch);
      browser.contexts().forEach(watch);
      try {
        await use();
      } finally {
        browser.off('context', watch);
      }
      // Expected failures may leave Playwright green. Only successful tests
      // can supply the observations required for every manifest entry.
      if (info.status !== 'passed' || info.expectedStatus !== 'passed') return;
      const http = Object.fromEntries(
        [...responses].map(([key, values]) => [key, [...values].sort()]),
      );
      appendFileSync(
        directory + '/cases.jsonl',
        JSON.stringify({
          name: info.title,
          pages: [...pages].sort(),
          http,
          unmatched,
        }) + '\n',
      );
    },
    { auto: true },
  ],
});
