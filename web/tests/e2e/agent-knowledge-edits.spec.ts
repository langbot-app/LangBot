import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  pipelineMetadata,
} from './fixtures/langbot-api';

const first = 'plugin:langbot-team/LocalAgent/default';
const other = 'plugin:example/Alternate/default';

async function openAgent(
  page: Page,
  grants?: string[],
  kind: 'agent' | 'pipeline' = 'agent',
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
        ...(name === other
          ? { supports_agentic_retrieval: false }
          : kind === 'pipeline'
            ? { supports_agentic_retrieval: true }
            : {}),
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
        'knowledge-bases': ['guide', 'faq', 'legacy', 'draft', 'foreign'],
      },
      [other]: { 'knowledge-bases': ['guide'] },
    },
    editable_knowledge_base_uuids: grants,
  };
  const writes: string[][] = [];
  const modes: (string | undefined)[] = [];
  const save = (next: {
    runner: { id: string };
    runner_config: Record<string, Record<string, unknown>>;
    editable_knowledge_base_uuids?: string[];
  }) => {
    const values = next.runner_config[next.runner.id];
    modes.push(values['knowledge-retrieval-mode'] as string | undefined);
    writes.push(next.editable_knowledge_base_uuids ?? []);
    Object.assign(config, next);
  };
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
      save(route.request().postDataJSON().config);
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
  if (kind === 'pipeline') {
    await page.route('**/api/v1/pipelines/_/metadata', (route) =>
      route.fulfill({
        json: { code: 0, data: { configs: [runner_config] } },
      }),
    );
    await page.route('**/api/v1/pipelines/pipeline-tools', (route) => {
      if (route.request().method() === 'PUT') {
        const update = route.request().postDataJSON().config.ai;
        expect(update).not.toHaveProperty('editable_knowledge_base_uuids');
        save(update);
      }
      const { runner, runner_config } = config;
      return route.fulfill({
        json: {
          code: 0,
          data: {
            pipeline: {
              uuid: 'pipeline-tools',
              name: 'Chat',
              description: '',
              emoji: '✨',
              config: {
                ai: { runner, runner_config },
                trigger: {},
                safety: {},
                output: {},
              },
            },
          },
        },
      });
    });
  }
  await page.goto(`/home/${kind}s?id=${kind}-tools`);
  return { writes, modes };
}

test('chat Agent grants only explicit edit access without changing retrieval', async ({
  page,
}) => {
  const { writes, modes } = await openAgent(page);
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
  expect(modes).toEqual([undefined]);
  await page.reload();
  await expect(guide).toHaveText('Can edit');
  await page.getByRole('combobox', { name: 'Runner' }).click();
  await page.getByRole('option', { name: 'Alternate' }).click();
  await expect(
    page.getByRole('button', { name: 'Agent-led search' }),
  ).toHaveCount(0);
  await expect(guide).toHaveText('Read only');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => writes).toEqual([['guide'], []]);
});

test('removing and adding a base again does not restore write access', async ({
  page,
}) => {
  const { writes } = await openAgent(page, ['guide', 'unused']);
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

for (const kind of ['agent', 'pipeline'] as const) {
  test(`${kind} opts into agentic retrieval without granting document access`, async ({
    page,
  }) => {
    const { writes, modes } = await openAgent(page, undefined, kind);
    const automatic = page.getByRole('button', { name: 'Automatic search' });
    const agentic = page.getByRole('button', { name: 'Agent-led search' });
    const save = page.getByRole('button', { name: 'Save', exact: true });
    await expect(automatic).toHaveAttribute('aria-pressed', 'true');
    await expect(page.getByText(/AgenticRAG/)).toBeVisible();
    await expect(save).toBeDisabled();
    if (kind === 'pipeline')
      await expect(
        page.getByRole('group', { name: 'Document access' }),
      ).toHaveCount(0);
    await agentic.click();
    await expect(
      page.getByText(/primary model cannot call tools/),
    ).toBeVisible();
    await save.click();
    await expect.poll(() => modes).toEqual(['agentic']);
    expect(writes).toEqual([[]]);
    await page.reload();
    await expect(agentic).toHaveAttribute('aria-pressed', 'true');
    await automatic.click();
    await save.click();
    await expect.poll(() => modes).toEqual(['agentic', 'automatic']);
    expect(writes).toEqual([[], []]);
    await page.reload();
    await expect(automatic).toHaveAttribute('aria-pressed', 'true');
    await expect(page.getByText(/AgenticRAG/)).toHaveCount(0);
  });
}

test('choosing the displayed default explicitly disables legacy plugin takeover', async ({
  page,
}) => {
  const { modes } = await openAgent(page);
  await page.getByRole('button', { name: 'Automatic search' }).click();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => modes).toEqual(['automatic']);
});
