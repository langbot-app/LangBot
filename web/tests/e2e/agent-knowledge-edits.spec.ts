import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  pipelineMetadata,
} from './fixtures/langbot-api';

const first = 'plugin:langbot-team/LocalAgent/default';
const other = 'plugin:example/Alternate/default';

async function openAgent(page: Page, grants?: string[]) {
  await installLangBotApiMocks(page, { authenticated: true });
  const runner = pipelineMetadata().configs[0];
  const selector = runner.stages[0];
  const options = [
    { name: first, label: { en_US: 'Local Agent' } },
    { name: other, label: { en_US: 'Alternate' } },
  ];
  const runner_config = {
    ...runner,
    stages: [
      { ...selector, config: [{ ...selector.config[0], options }] },
      ...options.map(({ name, label }) => ({
        name,
        label,
        config: [
          {
            id: 'knowledge-bases',
            name: 'knowledge-bases',
            type: 'knowledge-base-multi-selector',
            label: { en_US: 'Knowledge bases' },
            default: [],
          },
        ],
      })),
    ],
  };
  const bases = [
    ['guide', 'Guide', 'full_text'],
    ['faq', 'FAQ', 'hybrid'],
    ['legacy', 'Legacy', 'legacy'],
    ['original', 'Original vector index', 'vector'],
    ['draft', 'Draft', 'full_text'],
    ['foreign', 'External', 'vector'],
    ['unused', 'Unused', 'vector'],
  ].map(([uuid, name, retrieval_mode]) => ({
    uuid,
    name,
    retrieval_mode,
    initialized: uuid !== 'draft',
    knowledge_engine_plugin_id:
      uuid === 'foreign' ? 'example/Other' : 'langbot-team/LangRAG',
  }));
  const config = {
    runner: { id: first },
    runner_config: {
      [first]: {
        'knowledge-bases': [
          'guide',
          'faq',
          'legacy',
          'original',
          'draft',
          'foreign',
        ],
      },
      [other]: { 'knowledge-bases': ['guide'] },
    },
    editable_knowledge_base_uuids: grants,
  };
  const writes: string[][] = [];
  await page.route('**/api/v1/knowledge/bases', (route) =>
    route.fulfill({ json: { code: 0, data: { bases } } }),
  );
  await page.route('**/api/v1/agents/_/metadata', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: { runner_config, platform_tools: [], host_tools: [] },
      },
    }),
  );
  await page.route('**/api/v1/agents/agent-tools', (route) => {
    if (route.request().method() === 'PUT') {
      const next = route.request().postDataJSON().config;
      writes.push(next.editable_knowledge_base_uuids);
      Object.assign(config, next);
    }
    return route.fulfill({
      json: {
        code: 0,
        data: {
          agent: { kind: 'agent', name: 'Editor', uuid: 'agent-tools', config },
        },
      },
    });
  });
  await page.goto('/home/agents?id=agent-tools');
  return writes;
}

test('chat Agent grants only explicit edit access', async ({ page }) => {
  const writes = await openAgent(page);
  const group = page.getByRole('group', { name: 'Document access' });
  await expect(group.getByRole('combobox')).toHaveCount(2);
  await expect(group.getByRole('combobox')).toHaveText([
    'Read only',
    'Read only',
  ]);
  const guide = group.getByRole('combobox', { name: 'Guide' });
  await guide.click();
  await page.getByRole('option', { name: 'Can edit' }).click();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => writes).toEqual([['guide']]);
  await page.reload();
  await expect(guide).toHaveText('Can edit');
  await page.getByRole('combobox', { name: 'Runner' }).click();
  await page.getByRole('option', { name: 'Alternate' }).click();
  await expect(guide).toHaveText('Read only');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => writes).toEqual([['guide'], []]);
});

test('removing and adding a base again does not restore write access', async ({
  page,
}) => {
  const writes = await openAgent(page, ['guide', 'unused']);
  const guide = page
    .getByRole('group', { name: 'Document access' })
    .getByRole('combobox', { name: 'Guide' });
  await expect(guide).toHaveText('Can edit');
  const choose = async () => {
    await page.getByRole('button', { name: /Add knowledge base/i }).click();
    const dialog = page.getByRole('dialog');
    await dialog.getByText('Guide', { exact: true }).click();
    await dialog.getByRole('button', { name: /Confirm/i }).click();
  };
  await choose();
  await expect(guide).toHaveCount(0);
  await choose();
  await expect(guide).toHaveText('Read only');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => writes).toEqual([[]]);
});
