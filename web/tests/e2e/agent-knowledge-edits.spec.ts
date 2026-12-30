import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  pipelineMetadata,
} from './fixtures/langbot-api';

const first = 'plugin:langbot-team/LocalAgent/default';
const other = 'plugin:example/Alternate/default';

async function openAgent(
  page: Page,
  {
    selected = ['guide', 'faq', 'legacy', 'original', 'draft', 'foreign'],
    grants,
    lookup,
  }: {
    selected?: string[];
    grants?: string[];
    lookup?: boolean | 'unsupported';
  } = {},
) {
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
          ...(name === first && lookup !== 'unsupported'
            ? [
                {
                  id: 'knowledge-tool-enabled',
                  name: 'knowledge-tool-enabled',
                  type: 'boolean',
                  label: { en_US: 'Agent knowledge lookup' },
                  default: false,
                  show_if: {
                    field: 'advanced-settings',
                    operator: 'eq',
                    value: true,
                  },
                },
              ]
            : []),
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
        'knowledge-bases': selected,
        ...(typeof lookup === 'boolean'
          ? { 'knowledge-tool-enabled': lookup }
          : {}),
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
  await page.goto('/home/agents?id=agent-tools&tab=config');
  return { writes, config };
}

async function toggleBases(page: Page, ...names: string[]) {
  await page.getByRole('button', { name: /Add knowledge base/i }).click();
  const dialog = page.getByRole('dialog');
  for (const name of names)
    await dialog.getByText(name, { exact: true }).click();
  await dialog.getByRole('button', { name: /Confirm/i }).click();
}

function lookupSwitch(page: Page) {
  return page
    .getByText('Agent knowledge lookup', { exact: true })
    .locator('../..')
    .getByRole('switch');
}

test('existing bindings stay read-only and switching runners drops edit grants', async ({
  page,
}) => {
  const { writes } = await openAgent(page);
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
  const { writes, config } = await openAgent(page, {
    grants: ['guide', 'unused'],
    lookup: 'unsupported',
  });
  const guide = page
    .getByRole('group', { name: 'Document access' })
    .getByRole('combobox', { name: 'Guide' });
  await expect(guide).toHaveText('Can edit');
  await toggleBases(page, 'Guide');
  await expect(guide).toHaveCount(0);
  await toggleBases(page, 'Guide');
  await expect(guide).toHaveText('Read only');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => writes).toEqual([[]]);
  expect(config.runner_config[first]).not.toHaveProperty(
    'knowledge-tool-enabled',
  );
});

test('first binding enables lookup and only grants edits to supported LangRAG bases', async ({
  page,
}) => {
  const { writes, config } = await openAgent(page, {
    selected: [],
    lookup: false,
  });
  await toggleBases(
    page,
    'Guide',
    'FAQ',
    'Legacy',
    'Original vector index',
    'Draft',
    'External',
  );
  const access = page
    .getByRole('group', { name: 'Document access' })
    .getByRole('combobox');
  await expect(lookupSwitch(page)).toBeChecked();
  await expect(access).toHaveText(['Can edit', 'Can edit']);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => writes).toEqual([['guide', 'faq']]);
  expect(config.runner_config[first]).toEqual({
    'knowledge-bases': [
      'guide',
      'faq',
      'legacy',
      'original',
      'draft',
      'foreign',
    ],
    'knowledge-tool-enabled': true,
  });
  await page.reload();
  await expect(lookupSwitch(page)).toBeChecked();
  await expect(access).toHaveText(['Can edit', 'Can edit']);
});

test('adding a base to an older config enables lookup without upgrading existing read-only grants', async ({
  page,
}) => {
  const { writes, config } = await openAgent(page, { selected: ['guide'] });
  await expect(lookupSwitch(page)).not.toBeChecked();
  await toggleBases(page, 'FAQ');
  await expect(lookupSwitch(page)).toBeChecked();
  const access = page.getByRole('group', { name: 'Document access' });
  await expect(access.getByRole('combobox', { name: 'Guide' })).toHaveText(
    'Read only',
  );
  await expect(access.getByRole('combobox', { name: 'FAQ' })).toHaveText(
    'Can edit',
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => writes).toEqual([['faq']]);
  expect(config.runner_config[first]).toEqual({
    'knowledge-bases': ['guide', 'faq'],
    'knowledge-tool-enabled': true,
  });
});

test('later bindings respect lookup and edit opt-outs before and after saving', async ({
  page,
}) => {
  const { writes, config } = await openAgent(page, { selected: [] });
  await toggleBases(page, 'Guide');
  const lookup = lookupSwitch(page);
  await expect(lookup).toBeChecked();
  await lookup.click();
  const group = page.getByRole('group', { name: 'Document access' });
  const guide = group.getByRole('combobox', { name: 'Guide' });
  await guide.click();
  await page.getByRole('option', { name: 'Read only' }).click();
  await toggleBases(page, 'FAQ');
  await expect(lookup).not.toBeChecked();
  await expect(guide).toHaveText('Read only');
  await expect(group.getByRole('combobox', { name: 'FAQ' })).toHaveText(
    'Can edit',
  );
  const save = page.getByRole('button', { name: 'Save', exact: true });
  await save.click();
  await expect.poll(() => writes).toEqual([['faq']]);
  expect(config.runner_config[first]).toEqual({
    'knowledge-bases': ['guide', 'faq'],
    'knowledge-tool-enabled': false,
  });
  await page.reload();
  await toggleBases(page, 'External');
  await expect(lookup).not.toBeChecked();
  await expect(guide).toHaveText('Read only');
  await save.click();
  await expect.poll(() => writes).toEqual([['faq'], ['faq']]);
  expect(config.runner_config[first]).toEqual({
    'knowledge-bases': ['guide', 'faq', 'foreign'],
    'knowledge-tool-enabled': false,
  });
});
