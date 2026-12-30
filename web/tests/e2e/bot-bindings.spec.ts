import { expect, test, type Page } from '@playwright/test';
import { appendMessageRoutingTemplate } from '../../src/app/home/bots/components/bot-form/message-routing-template';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

const chat = { target_type: 'pipeline', target_uuid: 'chat' } as const;
const returns = { target_type: 'agent', target_uuid: 'returns' };
const inventory = { target_type: 'workflow', target_uuid: 'stock' };
const message = {
  event_pattern: 'message.received',
  enabled: true,
  priority: 10,
};
const contains = (value: string) => [
  { field: 'message_text', operator: 'contains', value },
];

// Deliberately out of order. The same processor can match multiple rules.
const routes = [
  {
    ...message,
    ...inventory,
    id: 'welcome',
    priority: 0,
    event_pattern: 'group.member_joined',
  },
  { ...message, ...chat, id: 'fallback', order: 2 },
  {
    ...message,
    ...returns,
    id: 'warranty',
    order: 3,
    filters: contains('warranty'),
  },
  {
    ...message,
    ...inventory,
    id: 'lookup',
    order: 1,
    filters: contains('stock'),
  },
  {
    ...message,
    ...returns,
    id: 'refund',
    priority: 20,
    filters: contains('refund'),
  },
  {
    ...message,
    ...returns,
    target_uuid: 'vip',
    id: 'vip',
    priority: 99,
    enabled: false,
  },
];

async function openBot(
  page: Page,
  options: Parameters<typeof installLangBotApiMocks>[1] = {},
  simple = false,
) {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
    storage: { 'langbot-assistant-open': 'false' },
    ...options,
  });
  const bot = {
    uuid: 'shop',
    name: 'Shop',
    adapter: 'playwright-adapter',
    enable: true,
    adapter_config: {},
    event_bindings: simple ? appendMessageRoutingTemplate([], chat) : routes,
    plugin_processors: simple
      ? []
      : [{ processor_uuid: 'archive', enabled: true }],
    command_settings: {
      enabled: false,
      prefixes: ['/'],
      processors: simple ? [] : [{ processor_uuid: 'ops', enabled: true }],
    },
  };
  const agents = [
    { uuid: 'chat', name: 'Answers', kind: 'pipeline' },
    { uuid: 'returns', name: 'Returns', kind: 'agent' },
    { uuid: 'vip', name: 'VIP', kind: 'agent' },
    {
      uuid: 'archive',
      name: 'Archive',
      kind: 'event_processor',
      capability: {
        supported_event_patterns: ['message.received', 'message.deleted'],
      },
    },
    { uuid: 'ops', name: 'Ops commands', kind: 'command_processor' },
  ];
  for (const [path, data] of Object.entries({
    'platform/bots': { bots: [bot] },
    'platform/bots/shop': { bot },
    agents: { agents },
    'agents/chat': { agent: agents[0] },
    workflows: { workflows: [{ uuid: 'stock', name: 'Inventory' }] },
  })) {
    await page.route('**/api/v1/' + path, (route) =>
      route.fulfill({ json: { code: 0, data } }),
    );
  }
  await page.goto('/home/bots?id=shop');
  await expect(page.getByTestId('bot-overview')).toBeVisible();
  return page.getByTestId('bot-bindings');
}

test('default private and group mention rules share one AI replies shortcut', async ({
  page,
}) => {
  const summary = await openBot(page, {}, true);
  const replies = page.getByTestId('bot-reply-overview');
  await expect(replies).toContainText('Answers');
  await expect(summary).toHaveCount(0);
  await replies.click();
  await expect(
    page.getByTestId('bot-replies').getByRole('heading', { name: 'Answers' }),
  ).toBeVisible();
});

test('rule priority and saved order apply separately from commands and listeners', async ({
  page,
}) => {
  const summary = await openBot(page);
  const rules = summary.locator('ol').getByRole('listitem');
  await expect(summary.getByText('6 linked processors')).toBeVisible();
  await expect(rules).toHaveText([
    /refund.*Returns/,
    /stock.*Inventory/,
    /Other messages.*Answers/,
    /warranty.*Shadowed by an earlier rule.*Returns/,
  ]);
  await expect(
    summary.getByRole('heading', { name: /Commands/ }),
  ).toBeVisible();
  await expect(
    summary.getByRole('listitem').filter({ hasText: 'Ops commands' }),
  ).toContainText('Disabled');
  await expect(
    summary.getByRole('heading', { name: /Also listening/ }),
  ).toBeVisible();
  await expect(summary.getByRole('link', { name: /Archive/ })).toHaveAttribute(
    'href',
    '/home/agents?id=archive',
  );

  const search = summary.getByRole('searchbox');
  await search.fill('Message received');
  await expect(summary.getByRole('link', { name: /Archive/ })).toBeVisible();
  await expect(summary).not.toContainText('Message deleted');
  await search.fill('vip');
  await expect(rules).toHaveText([/Disabled.*VIP/]);
  await search.fill('refund');
  await expect(rules).toHaveText([/refund.*Returns/]);
  await search.fill('unmatched');
  await expect(summary.getByRole('status')).toHaveText(
    'No matching processors or conditions',
  );
});

test('expanding and opening a condition edits its saved rule by ID without writing', async ({
  page,
}) => {
  const writes: string[] = [];
  page.on('request', (request) => {
    if (
      request.method() !== 'GET' &&
      new URL(request.url()).pathname === '/api/v1/platform/bots/shop'
    )
      writes.push(request.method());
  });
  const summary = await openBot(page);
  const joined = summary.getByRole('button', { name: /Member joined group/ });
  await expect(joined).toHaveCount(0);
  await summary.getByTestId('more-routes').click();
  await expect(summary.getByRole('link', { name: /Inventory/ })).toHaveCount(2);
  await joined.click();
  await expect(page).toHaveURL(/[?&]ruleId=welcome(&|$)/);
  const expanded = page
    .getByTestId('route-summary')
    .and(page.locator('[aria-expanded=true]'));
  await expect(expanded).toHaveAttribute('data-binding-id', 'welcome');
  await expect(expanded).toBeFocused();
  await expect(page.getByTestId('route-summary').nth(4)).toHaveAttribute(
    'data-binding-id',
    'welcome',
  );
  await expect(expanded).toBeInViewport();
  await expect(
    page.getByRole('heading', { name: 'Shop', exact: true }),
  ).toBeInViewport();
  await expect(
    page.locator('[data-binding-expanded=true]').getByRole('combobox').first(),
  ).toContainText('Member joined group');
  expect(writes).toEqual([]);
});

test('a processor lists all its conditions and search keeps the original rank across views', async ({
  page,
}) => {
  const summary = await openBot(page);
  await summary.getByText('By processor', { exact: true }).click();
  const directory = summary.getByTestId('binding-processors');
  await expect(directory.getByRole('link')).toHaveCount(6);
  const returnsRow = directory
    .locator(':scope > li')
    .filter({ hasText: 'Returns' });
  await expect(returnsRow).toHaveCount(1);
  await expect(returnsRow.getByRole('button')).toHaveText([
    /refund/,
    /warranty/,
  ]);
  await expect(
    directory.getByRole('link', { name: /Inventory/ }),
  ).toHaveAttribute('href', '/home/workflows?id=stock');
  await summary.getByRole('searchbox').fill('warranty');
  await expect(directory.getByRole('link')).toHaveCount(1);
  await expect(returnsRow).toContainText(/04.*warranty/);
  await summary.getByText('By rule', { exact: true }).click();
  await expect(summary.locator('ol li')).toHaveText([/04.*warranty.*Returns/]);
});

test('read-only members can inspect bindings but cannot edit or delegate', async ({
  page,
}) => {
  const viewer = makeWorkspaceEntry('view', 'Shared', 'local');
  viewer.membership.role = 'viewer';
  viewer.permissions = ['workspace.view', 'resource.view'];
  const summary = await openBot(page, { workspaces: [viewer] });
  await expect(summary.getByRole('link', { name: /Inventory/ })).toBeVisible();
  await expect(
    summary.getByRole('button', {
      name: /Manage routes|refund|Commands|Also listening/,
    }),
  ).toHaveCount(0);
  await expect(summary.getByTestId('assistant-review')).toHaveCount(0);
  await summary.getByText('By processor', { exact: true }).click();
  await expect(
    summary.getByTestId('binding-processors').getByRole('button'),
  ).toHaveCount(0);
});

test('a routing review only drafts a question in the context of the current bot', async ({
  page,
}) => {
  const summary = await openBot(page);
  const writes: string[] = [];
  page.on('request', (request) => {
    if (
      request.method() !== 'GET' &&
      /\/assistant\/conversations|\/platform\/bots/.test(request.url())
    )
      writes.push(request.url());
  });
  await summary.getByTestId('assistant-review').click();
  const draft = page.locator('[data-assistant-panel] textarea');
  await expect(draft).toHaveValue(
    /priority order.*commands and parallel listeners.*without applying them/,
  );
  await expect(draft).not.toHaveValue(/refund|warranty/);
  await expect(page.getByTestId('assistant-page')).toContainText('Shop');
  expect(writes).toEqual([]);
});
