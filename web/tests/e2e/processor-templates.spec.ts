import { expect, test } from '@playwright/test';
import {
  installLangBotApiMocks,
  pipelineMetadata,
} from './fixtures/langbot-api';

const ok = (data: object) => ({ json: { code: 0, data } });

test('invalid Space links have no creation instructions and lead back to processors', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.setViewportSize({ width: 375, height: 812 });
  for (const kind of ['workflow', 'prompt']) {
    await page.goto('/home/use-' + kind);
    const main = page.locator('main');
    await expect(main.getByRole('alert')).toContainText('Invalid link');
    await expect(main.getByText('Use a workflow template')).toHaveCount(0);
    await main.getByRole('link', { name: 'Back to processors' }).click();
    await expect(page).toHaveURL(/\/home\/agents$/);
  }
});

test('cancelling a prompt replacement keeps the draft and empty selectors cannot apply stale results', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const metadata = pipelineMetadata(true);
  const runner = metadata.configs[0].stages[1];
  const fields = [
    {
      id: 'prompt',
      name: 'prompt',
      type: 'prompt-editor',
      required: true,
      label: { en_US: 'System prompt' },
      default: [{ role: 'system', content: 'Draft' }],
    },
    {
      id: 'knowledge',
      name: 'knowledge-bases',
      type: 'knowledge-base-multi-selector',
      label: { en_US: 'Knowledge' },
      default: [],
    },
  ];
  await page.route('**/api/v1/pipelines/_/metadata', (route) =>
    route.fulfill(
      ok({
        configs: [
          {
            ...metadata.configs[0],
            stages: [
              metadata.configs[0].stages[0],
              { ...runner, config: [...runner.config, ...fields] },
            ],
          },
        ],
      }),
    ),
  );
  await page.route('**/api/v1/space-share/prompts/library**', (route) => {
    const q = new URL(route.request().url()).searchParams.get('q');
    return route.fulfill(
      ok({
        prompts: q
          ? []
          : [
              {
                prompt_id: 'qa',
                name: 'welcome',
                author: 'qa',
                label: { en_US: 'Welcome' },
                description: { en_US: 'Helper' },
                kind: 'messaging',
                language: 'en-US',
                tags: [],
                messages: [{ role: 'system', content: 'New prompt' }],
                version: 1,
                use_count: 4,
                favorite_count: 2,
              },
            ],
      }),
    );
  });
  await page.route('**/api/v1/knowledge/bases', (route) =>
    route.fulfill(ok({ bases: [] })),
  );
  await page.goto('/home/pipelines?id=pipeline-workbench&tab=config');
  const draft = page.getByTestId('chat-config').locator('textarea').first();
  await draft.fill('Unsaved prompt');
  await page.getByRole('button', { name: 'Prompt library' }).click();
  const dialog = page.getByRole('dialog');
  const replace = dialog.getByRole('button', {
    name: 'Replace current prompt',
  });
  await replace.click();
  await page
    .getByRole('alertdialog')
    .getByRole('button', { name: 'Cancel' })
    .click();
  await expect(replace).toBeFocused();
  await dialog.getByRole('textbox').fill('unavailable');
  await expect(replace).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(
    page.getByRole('button', { name: 'Prompt library' }),
  ).toBeFocused();
  await expect(draft).toHaveValue('Unsaved prompt');
  await page.getByRole('button', { name: 'Add Knowledge Base' }).click();
  await expect(dialog.getByRole('status')).toContainText(
    'No knowledge bases yet',
  );
  await expect(dialog.getByRole('button', { name: 'Confirm' })).toBeDisabled();
  await page.keyboard.press('Escape');
  await page.getByTestId('processor-overview-tab').click();
  await page.getByTestId('processor-editor-tab').click();
  await expect(draft).toHaveValue('Unsaved prompt');
});
