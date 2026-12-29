import { appendFileSync } from 'node:fs';
import { expect, test, type Page } from './observed';
import { api, openApp, pipelineId, restartCore } from './stack';

const plan: Record<string, [number, string][]> = JSON.parse(
  process.env.LANGBOT_BROWSER_PLAN!,
);
const path = (id: string) => '/api/v1/pipelines/' + id;
const address = (id: string) => '/home/pipelines?id=' + id;
const input = (page: Page) =>
  page.getByPlaceholder('Send Private Chat message...');
const prefix = (page: Page) =>
  page
    .getByRole('region', { name: 'Configuration', exact: true })
    .getByRole('textbox');
const runner = 'plugin:e2e/agent-runner-qa/default';

async function play(
  name: string,
  action: (index: number, operation: string, step: number) => Promise<void>,
) {
  for (const [step, [index, operation]] of plan[name].entries()) {
    await test.step(`${name}-${step} ${operation} on ${index}`, () =>
      action(index, operation, step));
    appendFileSync(
      process.env.LANGBOT_BROWSER_OBSERVATIONS + '/steps.txt',
      `${name}-${step}:${index}:${operation}\n`,
    );
  }
}

async function send(page: Page, text: string, value: string) {
  await expect(input(page)).toBeEnabled({ timeout: 20_000 });
  await input(page).fill(text);
  await input(page).press('Enter');
  await expect(
    page.getByText(value + ': ' + text, { exact: true }),
  ).toBeVisible({ timeout: 20_000 });
}

test('interleave drafts, renames, saves and reloads on two independent chat copies', async ({
  page,
  context,
  request,
}) => {
  const read = async (id: string) =>
    (await api(request, 'GET', path(id))).pipeline;
  const original = await read(pipelineId);
  const editors: {
    tab: Page;
    id: string;
    name: string;
    saved: string;
    draft: string;
  }[] = [];
  for (const tab of [page, await context.newPage()]) {
    const { uuid } = await api(request, 'POST', path(pipelineId) + '/copy', {});
    await openApp(tab, address(uuid));
    await expect(prefix(tab)).toHaveValue('e2e echo');
    editors.push({
      tab,
      id: uuid,
      name: original.name + ' (Copy)',
      saved: 'e2e echo',
      draft: 'e2e echo',
    });
  }
  expect(editors[0].id).not.toBe(editors[1].id);
  await play('edits', async (index, op, step) => {
    const model = editors[index];
    const { tab, id } = model;
    if (op === 'draft') {
      model.draft = `Desk ${step} 北区`;
      await prefix(tab).fill(model.draft);
    } else if (op === 'save') {
      const [response] = await Promise.all([
        tab.waitForResponse(
          (r) => r.request().method() === 'PUT' && r.url().endsWith(path(id)),
        ),
        tab.getByRole('button', { name: 'Save', exact: true }).click(),
      ]);
      expect((await response.json()).code).toBe(0);
      model.saved = model.draft;
    } else if (op === 'reload') {
      await tab.reload();
      model.draft = model.saved;
    } else if (op === 'rename' || op === 'cancel') {
      const title = 'Edit basic information';
      await tab.getByRole('button', { name: title }).click();
      const dialog = tab.getByRole('dialog', { name: title });
      const name = `Office ${index} — ${step}`;
      await dialog.getByLabel('Name', { exact: true }).fill('  ' + name + '  ');
      await dialog
        .getByRole('button', {
          name: op === 'rename' ? 'Save' : 'Cancel',
          exact: true,
        })
        .click();
      await expect(dialog).toHaveCount(0);
      if (op === 'rename') model.name = name;
    } else throw new Error('Unknown edit operation');
    for (const item of editors) {
      await expect(prefix(item.tab)).toHaveValue(item.draft);
      const stored = await read(item.id);
      expect(stored.name).toBe(item.name);
      expect(stored.config.ai.runner_config[runner]).toEqual({
        prefix: item.saved,
        hidden: { keep: [null, false, '  raw  '] },
      });
    }
  });
  for (const item of editors) {
    await item.tab.reload();
    await send(item.tab, 'verify persisted configuration', item.saved);
  }
  expect((await read(pipelineId)).config).toEqual(original.config);
});

test('shuffle sends, resets and reloads without losing or leaking another tab history', async ({
  page,
  context,
  request,
}) => {
  const root = path(pipelineId) + '/ws';
  const sessions: { tab: Page; id: string; turns: string[] }[] = [];
  for (const tab of [page, await context.newPage()]) {
    const [socket] = await Promise.all([
      tab.waitForEvent(
        'websocket',
        (ws) => new URL(ws.url()).pathname === root + '/connect',
      ),
      openApp(tab, address(pipelineId)),
    ]);
    const id = new URL(socket.url()).searchParams.get('session_id');
    if (!id) throw new Error('Missing WebSocket session');
    sessions.push({ tab, id, turns: [] });
  }
  expect(sessions[0].id).not.toBe(sessions[1].id);
  const sent: string[] = [];
  await play('messages', async (index, op, step) => {
    const model = sessions[index];
    const { tab, id } = model;
    if (op === 'send') {
      const text = `parcel-${index}-${step}-北`;
      await send(tab, text, 'e2e echo');
      sent.push(text);
      model.turns.push(text);
    } else if (op === 'reload') {
      await tab.reload();
      await expect(input(tab)).toBeEnabled({ timeout: 20_000 });
    } else if (op === 'reset') {
      const [response] = await Promise.all([
        tab.waitForResponse((r) => {
          const url = new URL(r.url());
          return (
            r.request().method() === 'POST' &&
            url.pathname === root + '/reset/person' &&
            url.searchParams.get('session_id') === id
          );
        }),
        tab
          .getByRole('button', { name: 'Reset Conversation', exact: true })
          .click(),
      ]);
      expect((await response.json()).code).toBe(0);
      model.turns = [];
    } else throw new Error('Unknown chat operation');
    for (const item of sessions) {
      const history =
        root + '/messages/person?session_id=' + encodeURIComponent(item.id);
      await expect
        .poll(async () => (await api(request, 'GET', history)).messages)
        .toMatchObject(
          item.turns.flatMap((text) => [
            { role: 'user', message_chain: [{ type: 'Plain', text }] },
            { role: 'assistant', is_final: true },
          ]),
        );
      for (const text of sent) {
        await expect(
          item.tab.getByText('e2e echo: ' + text, { exact: true }),
        ).toHaveCount(item.turns.includes(text) ? 1 : 0);
      }
    }
  });
});

test('reconcile a generated chat copy tree across cancellation, restart and removal', async ({
  page,
  request,
}) => {
  const list = async () => {
    const { pipelines }: { pipelines: { uuid: string }[] } = await api(
      request,
      'GET',
      '/api/v1/pipelines',
    );
    return pipelines.map((row) => row.uuid).sort();
  };
  const initial = await list();
  const live = [pipelineId];
  const get = async (id: string) =>
    (await api(request, 'GET', path(id))).pipeline;
  const source = await get(pipelineId);
  await openApp(page, address(pipelineId));
  await play('copies', async (index, op) => {
    const target = live[index];
    if (op === 'restart') {
      await page.goto('about:blank');
      await restartCore();
    } else {
      await page.goto(address(target));
      await expect(prefix(page)).toHaveValue('e2e echo');
      const panel = page.locator('[data-policy-setting="manage"]');
      await panel.getByRole('button', { name: /^Manage/ }).click();
      const label = op.endsWith('copy') ? 'Copy' : 'Delete';
      await panel.getByRole('button', { name: label, exact: true }).click();
      const dialog = page.getByRole('dialog', { name: 'Confirm ' + label });
      if (op === 'copy') {
        const [result] = await Promise.all([
          page.waitForResponse(
            (r) =>
              r.request().method() === 'POST' &&
              r.url().endsWith(path(target) + '/copy'),
          ),
          dialog.getByRole('button', { name: 'Confirm', exact: true }).click(),
        ]);
        const id = (await result.json()).data.uuid;
        expect(live).not.toContain(id);
        live.push(id);
        await expect(page).toHaveURL('/home/pipelines');
      } else if (op === 'delete') {
        expect(target).not.toBe(pipelineId);
        await dialog.getByRole('button', { name: 'Confirm Delete' }).click();
        await expect(page).toHaveURL('/home/pipelines');
        live.splice(index, 1);
      } else if (op === 'cancel-copy' || op === 'cancel-delete') {
        await dialog.getByRole('button', { name: 'Cancel' }).click();
        await expect(dialog).toHaveCount(0);
      } else throw new Error('Unknown copy operation');
    }
    expect(await list()).toEqual([...initial, ...live.slice(1)].sort());
    for (const id of live) {
      expect((await get(id)).config.ai.runner_config[runner]).toEqual(
        source.config.ai.runner_config[runner],
      );
    }
  });
  await page.goto(address(live[1]));
  await send(page, 'survivor', 'e2e echo');
});
