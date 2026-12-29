import { expect, type Page } from './observed';
import { api, openApp } from './stack';

export const migration = '/api/v1/knowledge/migration';
export const bases = '/api/v1/knowledge/bases';
export const current = process.env.LANGBOT_CURRENT_SHELF!;
export const backup: string[] = JSON.parse(process.env.LANGBOT_BACKUP_IDS!);
export const dialog = (page: Page) =>
  page.getByRole('dialog', { name: 'Knowledge Base Migration' });
export const status = async (page: Page) =>
  api(page.request, 'GET', migration + '/status');
export const ids = async (page: Page) => {
  const { bases: items }: { bases: { uuid: string }[] } = await api(
    page.request,
    'GET',
    bases,
  );
  return items.map((item) => item.uuid).sort();
};

export async function prompt(page: Page) {
  await openApp(page, '/home/knowledge');
  const modal = dialog(page);
  await expect(modal).toContainText(
    'Found 2 knowledge base(s) to migrate (2 internal, 0 external).',
  );
  await expect(
    modal.getByRole('button', { name: 'Migrate Data Only' }),
  ).toBeEnabled();
  return modal;
}

export async function afterDecision(page: Page, expectedIds: string[]) {
  const [read] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith(migration + '/status')),
    openApp(page, '/home/knowledge?id=' + current),
  ]);
  expect(await read.json()).toMatchObject({
    code: 0,
    data: { needed: false, internal_kb_count: 0, external_kb_count: 0 },
  });
  await expect(
    page.getByText('Current shelf', { exact: true }).first(),
  ).toBeVisible();
  await expect(dialog(page)).toHaveCount(0);
  expect(await ids(page)).toEqual([...expectedIds].sort());
  const { base } = await api(page.request, 'GET', bases + '/' + current);
  expect(base).toMatchObject({
    uuid: current,
    name: 'Current shelf',
    knowledge_engine_plugin_id: 'langbot-team/LangRAG',
  });
}
