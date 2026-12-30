import { expect, test, type Locator, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

test('workflow quota does not consume pipeline quota or block unrelated resources', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.route('**/api/v1/system/info', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          debug: false,
          version: 'workflow-quota-test',
          edition: 'community',
          enable_marketplace: true,
          limitation: {
            max_bots: 1,
            max_pipelines: 1,
            max_workflows: 1,
            max_extensions: 1,
            max_knowledge_bases: 1,
          },
          wizard_status: 'completed',
        },
      },
    }),
  );
  await page.route(
    (url) => url.pathname === '/api/v1/workflows',
    (route) =>
      route.fulfill({
        json: {
          code: 0,
          data: {
            workflows: [{ uuid: 'quota-workflow', name: 'Existing workflow' }],
          },
        },
      }),
  );
  await page.goto('/home/agents?id=new');
  for (const name of ['Create Bots', 'Create Processors', 'Create Knowledge']) {
    await expect(page.getByRole('button', { name, exact: true })).toBeEnabled();
  }
  await page.locator('[data-processor-kind="workflow"]').click();
  await expect(
    page.getByRole('button', { name: 'Next', exact: true }),
  ).toBeDisabled();
  await page.locator('[data-processor-kind="pipeline"]').click();
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await page.locator('#agent-create-form').getByRole('combobox').click();
  await page.getByRole('option', { name: /Local Agent/ }).click();
  await expect(
    page.getByRole('button', { name: 'Create', exact: true }),
  ).toBeEnabled();
});

interface Graph {
  share_sandbox?: boolean;
  nodes: { id: string; config: Record<string, unknown> }[];
  edges: { from: string; to: string }[];
}

const step = (id: string, type: string, config: object, x = 0, y = 0) => ({
  id,
  type,
  name: '',
  config,
  position: { x, y },
});

async function mockWorkflow(page: Page, graph: object) {
  const calls: { saved?: { graph: Graph }; tested?: Record<string, unknown> } =
    {};
  const workflow = {
    uuid: 'workflow-1',
    name: 'Community helper',
    description: '',
    timezone: 'UTC',
    graph,
  };
  await page.route('**/api/v1/workflows**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    const method = route.request().method();
    let data: unknown = { workflows: [workflow] };
    if (path.endsWith('/test')) {
      calls.tested = route.request().postDataJSON();
      data = {
        execution_uuid: 'run-1',
        status: 'completed',
        replies: ['Welcome!'],
        steps: [
          {
            seq: 1,
            node_id: 'join',
            node_type: 'start',
            node_name: 'join',
            status: 'completed',
            outputs: { event: { member: { nickname: 'Ann' } } },
          },
          {
            seq: 2,
            node_id: 'welcome',
            node_type: 'reply',
            node_name: 'welcome',
            status: 'completed',
          },
        ],
      };
    } else if (path.endsWith('/executions'))
      data = { executions: [], total: 0 };
    else if (path.endsWith('/_/node-types'))
      data = {
        node_types: ['llm', 'reply', 'random'].map((type) => ({ type })),
        platform_tools: [],
      };
    else if (path.endsWith('/workflow-1')) {
      if (method === 'PUT') {
        calls.saved = route.request().postDataJSON();
        Object.assign(workflow, calls.saved);
      }
      data = { workflow, issues: [] };
    } else if (method === 'POST')
      data = {
        workflow: { ...workflow, ...route.request().postDataJSON() },
        issues: [],
      };
    await route.fulfill({ json: { code: 0, data } });
  });
  return calls;
}

const twoFlows = () => ({
  nodes: [
    step('msg', 'start', { type: 'message' }),
    step(
      'join',
      'start',
      { type: 'event', events: ['group.member_joined'] },
      400,
    ),
    step('answer', 'reply', { text: 'Hi {{ msg.sender_name }}' }, 0, 300),
    step('welcome', 'reply', { text: 'Welcome' }, 400, 340),
  ],
  edges: [
    { from: 'msg', to: 'answer' },
    { from: 'join', to: 'welcome' },
  ],
});

async function openEditor(page: Page) {
  await page.goto('/home/workflows?id=workflow-1');
  // The editor chunk is compiled on first use by the dev server.
  await expect(page.getByTestId('step-welcome')).toBeVisible({
    timeout: 20_000,
  });
  // Wait for the initial fit so handles stop moving.
  await page.waitForTimeout(800);
}

async function dragTo(page: Page, from: Locator, to: Locator) {
  const a = (await from.boundingBox())!;
  const b = (await to.boundingBox())!;
  await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2);
  await page.mouse.down();
  await page.mouse.move(a.x + 20, a.y + 20, { steps: 4 });
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2, { steps: 10 });
  await page.mouse.up();
}

test('creating a workflow only asks for its name and opens the canvas', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await mockWorkflow(page, {
    nodes: [step('start', 'start', { type: 'message' })],
    edges: [],
  });
  await page.goto('/home/agents?id=new');
  await page.locator('[data-processor-kind="workflow"]').click();
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await page.locator('input[name="name"]').fill('Created workflow');
  await page.getByRole('button', { name: 'Create', exact: true }).click();
  await expect(page).toHaveURL(/\/home\/workflows\?id=workflow-1/);
  await expect(page.getByTestId('workflow-template-chooser')).toBeVisible();
  await page.setViewportSize({ width: 320, height: 680 });
  await page.getByTestId('workflow-preset-intent').click();
  await expect(page.getByTestId('step-reply_1')).toBeInViewport({
    ratio: 0.98,
  });
  await expect(page.getByTestId('step-reply_2')).toBeInViewport({
    ratio: 0.98,
  });
  await expect(page.getByTestId('step-classify_1')).toBeVisible();
  await expect(page.locator('.react-flow__edge-sequence')).toHaveCount(4);
});

test('variables are lines that can be dragged, removed and undone', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const calls = await mockWorkflow(page, twoFlows());
  await openEditor(page);
  const lines = page.locator('.react-flow__edge-data');
  await expect(page.locator('.react-flow__edge-sequence')).toHaveCount(2);
  await expect(lines).toHaveCount(1);
  // Inputs sit on the left only; a reply has nothing on its right.
  await expect(
    page.getByTestId('step-answer').locator('.react-flow__handle-left'),
  ).toHaveCount(1);
  await expect(
    page.getByTestId('step-answer').locator('.react-flow__handle-right'),
  ).toHaveCount(0);
  const member = page
    .getByTestId('step-join')
    .locator('[data-handleid="out:event.group.name"]');
  const drop = (id: string) =>
    page.getByTestId(`step-${id}`).locator('[data-handleid="in:text"]');
  const inputNets = page
    .getByTestId('in-welcome-text')
    .locator('[title$=" connected data paths"]');
  await expect(inputNets).toHaveCount(0);
  await dragTo(page, member, drop('welcome'));
  await expect(lines).toHaveCount(2);
  await expect(inputNets).toHaveAttribute('title', '1 connected data paths');
  await page
    .getByTestId('variable-sources')
    .getByRole('button', { name: 'Remove this variable' })
    .click();
  await expect(lines).toHaveCount(1);
  await expect(inputNets).toHaveCount(0);
  await page.getByRole('button', { name: 'Undo' }).click();
  await expect(lines).toHaveCount(2);
  await expect(inputNets).toHaveAttribute('title', '1 connected data paths');
  await page.getByTestId('step-join').hover({ position: { x: 25, y: 20 } });
  await expect(page.getByTestId('step-welcome')).toHaveClass(/ring-violet-400/);
  await expect(page.getByTestId('step-answer')).not.toHaveClass(
    /ring-violet-400/,
  );
  await page.getByTestId('step-msg').hover({ position: { x: 25, y: 20 } });
  await expect(page.getByTestId('step-answer')).toHaveClass(/ring-violet-400/);
  await expect(page.getByTestId('step-welcome')).not.toHaveClass(
    /ring-violet-400/,
  );
  // A step of another flow cannot be used.
  await page.waitForTimeout(400);
  await dragTo(page, member, drop('answer'));
  await expect(lines).toHaveCount(2);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect
    .poll(
      () =>
        calls.saved?.graph.nodes.find((node) => node.id === 'welcome')?.config
          .text,
    )
    .toBe('Welcome {{ join.event.group.name }}');
});

test('sequence-edge controls follow the selected connection', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const calls = await mockWorkflow(page, twoFlows());
  await openEditor(page);
  const edge = (id: string) => page.getByTestId(`rf__edge-flow:${id}:`);
  const clickEdge = async (id: string) => {
    // Vertical paths can have zero-width boxes. Use a point on the curve.
    const point = await edge(id)
      .locator('path.react-flow__edge-path')
      .evaluate((el) => {
        const path = el as SVGPathElement;
        const local = path.getPointAtLength(path.getTotalLength() / 3);
        const { x, y } = local.matrixTransform(path.getScreenCTM()!);
        return { x, y };
      });
    await page.mouse.click(point.x, point.y);
    await page.mouse.move(10, 10);
  };

  await clickEdge('join');
  await expect(edge('join')).toHaveClass(/\bselected\b/);
  const controls = page.locator(
    '.react-flow__edgelabel-renderer .pointer-events-auto',
  );
  await controls.getByTestId('add-step').focus();
  await page.keyboard.press('Enter');
  await expect(page.getByTestId('step-picker')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.getByTestId('step-picker')).toHaveCount(0);

  await clickEdge('msg');
  await expect(edge('join')).not.toHaveClass(/\bselected\b/);
  await expect(edge('msg')).toHaveClass(/\bselected\b/);
  await controls.getByRole('button', { name: 'Remove connection' }).click();
  await expect(edge('msg')).toHaveCount(0);
  await expect(edge('join')).toHaveCount(1);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect
    .poll(() => calls.saved?.graph.edges)
    .toEqual([{ from: 'join', to: 'welcome' }]);
});

test('each chosen event becomes a start, and flows can share a step', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const calls = await mockWorkflow(page, twoFlows());
  await openEditor(page);
  const chips = page.locator('[data-testid^="start-chip-"]');
  await expect(chips).toHaveCount(2);
  await page.getByTestId('add-start').click();
  await page
    .getByRole('menuitem')
    .filter({ hasText: 'Platform event' })
    .click();
  const dialog = page.getByRole('dialog');
  await dialog.getByRole('checkbox').nth(1).click();
  await dialog.getByRole('checkbox').nth(2).click();
  await dialog.getByRole('button', { name: 'Add 2 start(s)' }).click();
  await expect(chips).toHaveCount(4);
  await page.getByRole('button', { name: 'Step details' }).click();
  await page.waitForTimeout(400);
  await page.getByRole('button', { name: 'Tidy up' }).click();
  await page.waitForTimeout(900);
  await dragTo(
    page,
    page.getByTestId('step-start').locator('.react-flow__handle-bottom'),
    page.getByTestId('step-welcome').locator('.react-flow__handle-top'),
  );
  await expect(page.locator('.react-flow__edge-sequence')).toHaveCount(3);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect
    .poll(() => calls.saved?.graph.edges)
    .toContainEqual({ from: 'start', to: 'welcome' });
});

test('a test run starts from the chosen start', async ({ page }) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const calls = await mockWorkflow(page, twoFlows());
  await openEditor(page);
  await page.getByRole('button', { name: 'Test run', exact: true }).click();
  await page.getByLabel('Start from').click();
  await page.getByRole('option').nth(1).click();
  await page.getByRole('button', { name: 'Simulate event' }).click();
  await expect(page.getByTestId('test-reply')).toHaveText('Welcome!');
  expect(calls.tested).toMatchObject({
    start: 'join',
    event: { type: 'group.member_joined' },
  });
});

test('a test run waits at an ask step for buttons and forms', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await mockWorkflow(page, twoFlows());
  const sent: Record<string, unknown>[] = [];
  const ask = 'Which one?\n[Leave / Other]';
  await page.route('**/api/v1/workflows/workflow-1/test', async (route) => {
    const body = route.request().postDataJSON();
    sent.push(body);
    const answer = body.answer as Record<string, unknown> | undefined;
    const base = { execution_uuid: 'run-1', steps: [], session_id: 's' };
    const data = !answer
      ? {
          ...base,
          status: 'waiting',
          replies: [ask],
          question: {
            interaction_id: 'q1',
            kind: 'choice',
            title: 'Which one?',
            actions: [
              { id: 'a', label: 'Leave', style: 'primary' },
              { id: 'b', label: 'Other' },
            ],
            fields: [],
            expires_at: 0,
          },
        }
      : answer.interaction_id === 'q1'
        ? {
            ...base,
            status: 'waiting',
            replies: [ask, 'Fill in'],
            question: {
              interaction_id: 'q2',
              kind: 'form',
              title: 'Fill in',
              actions: [],
              fields: [
                { id: 'days', label: 'Days', type: 'number', required: true },
                {
                  id: 'urgent',
                  label: 'Urgent',
                  type: 'boolean',
                  required: false,
                },
              ],
              expires_at: 0,
            },
          }
        : {
            ...base,
            status: 'completed',
            replies: [ask, 'Fill in', '2 days'],
            steps: [
              {
                seq: 1,
                node_id: 'msg',
                node_type: 'start',
                node_name: 'msg',
                status: 'completed',
              },
            ],
          };
    await route.fulfill({ json: { code: 0, data } });
  });
  await openEditor(page);
  await page.getByRole('button', { name: 'Test run', exact: true }).click();
  await page.getByLabel('Type a message…').fill('hi');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  const question = page.getByTestId('test-question');
  await expect(question).toContainText('Waiting for your answer');
  // A new message waits until the question is answered.
  await page.getByLabel('Type a message…').fill('next');
  await expect(
    page.getByRole('button', { name: 'Send', exact: true }),
  ).toBeDisabled();
  await question.getByRole('button', { name: 'Leave' }).click();
  await expect(page.getByTestId('test-answer')).toHaveText('Leave');
  expect(sent[0]).toMatchObject({ text: 'hi', interactive: true });
  expect(sent[1]).toMatchObject({
    answer: { interaction_id: 'q1', action_id: 'a' },
  });
  const submit = question.getByRole('button', { name: 'Submit' });
  await expect(submit).toBeDisabled();
  await question.getByLabel('Days').fill('2');
  await question.getByLabel('Urgent').click();
  await submit.click();
  await expect(page.getByTestId('test-reply').last()).toHaveText('2 days');
  await expect(question).toHaveCount(0);
  await expect(page.getByTestId('test-answer')).toHaveText([
    'Leave',
    'Days: 2\nUrgent: ✓',
  ]);
  expect(sent[2]).toMatchObject({
    answer: { interaction_id: 'q2', values: { days: '2', urgent: true } },
  });
  // Answered: the conversation goes on.
  await expect(
    page.getByRole('button', { name: 'Send', exact: true }),
  ).toBeEnabled();
});

test('each pane has one toggle and the canvas scales with the space left', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await mockWorkflow(page, twoFlows());
  await openEditor(page);
  // Where every card is, as a share of the canvas width.
  const shares = async () => {
    await page.waitForTimeout(500);
    const canvas = (await page.getByTestId('workflow-canvas').boundingBox())!;
    const cards = await Promise.all(
      ['msg', 'join', 'answer', 'welcome'].map(async (id) => {
        const box = (await page.getByTestId(`step-${id}`).boundingBox())!;
        return [
          (box.x - canvas.x) / canvas.width,
          (box.x + box.width - canvas.x) / canvas.width,
        ];
      }),
    );
    return { width: canvas.width, cards: cards.flat() };
  };
  const same = (
    a: Awaited<ReturnType<typeof shares>>,
    b: Awaited<ReturnType<typeof shares>>,
  ) => a.cards.forEach((value, i) => expect(value).toBeCloseTo(b.cards[i], 2));
  const details = page.getByRole('button', { name: 'Step details' });
  const testRun = page.getByRole('button', { name: 'Test run', exact: true });
  const closed = await shares();

  await testRun.click();
  await expect(testRun).toHaveAttribute('aria-pressed', 'true');
  const open = await shares();
  expect(open.width).toBeLessThan(closed.width - 200);
  same(open, closed);

  await testRun.click();
  await expect(testRun).toHaveAttribute('aria-pressed', 'false');
  const again = await shares();
  expect(again.width).toBeCloseTo(closed.width, 0);
  same(again, closed);

  // Choosing a step opens its details; only the button closes them.
  await page.getByTestId('step-answer').click({ position: { x: 60, y: 12 } });
  await expect(details).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByTestId('step-panel')).toBeVisible();
  await expect(
    page.getByTestId('step-panel').getByRole('button', { name: 'Close' }),
  ).toHaveCount(0);
  await details.click();
  await expect(details).toHaveAttribute('aria-pressed', 'false');
  same(await shares(), closed);
});

test('each variable has its own colour and can be traced', async ({ page }) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const graph = twoFlows();
  graph.nodes[2].config = { text: 'Hi {{ msg.sender_name }}: {{ msg.text }}' };
  await mockWorkflow(page, graph);
  await openEditor(page);
  const lines = page.locator('.react-flow__edge-data');
  await expect(lines).toHaveCount(2);
  const paths = lines.locator('path.react-flow__edge-path');
  const strokes = await paths.evaluateAll((all) =>
    all.map((path) => getComputedStyle(path).stroke),
  );
  expect(new Set(strokes).size).toBe(2);
  // Switching ports on the same card must switch the highlighted variable.
  const lineFor = (key: string) =>
    page.locator(
      `.react-flow__edge-data[data-id^="data:msg:${key}:answer:"] path.react-flow__edge-path`,
    );
  await page.getByTestId('out-msg-text').hover();
  await expect(lineFor('text')).toHaveCSS('opacity', '1');
  await expect(lineFor('sender_name')).toHaveCSS('opacity', '0.1');
  await page.getByTestId('out-msg-sender_name').hover();
  await expect(lineFor('text')).toHaveCSS('opacity', '0.1');
  await expect(lineFor('sender_name')).toHaveCSS('opacity', '1');
  // Leaving the port and enabling all variable lines restores both.
  const allLines = page.getByRole('button', { name: 'All variable lines' });
  await allLines.click();
  await expect(allLines).toHaveAttribute('aria-pressed', 'true');
  await expect(lineFor('text')).toHaveCSS('opacity', '1');
  await expect(lineFor('sender_name')).toHaveCSS('opacity', '1');
  await allLines.click();
  // Pointing at a line names it.
  const spot = await paths.first().evaluate((node) => {
    const path = node as SVGPathElement;
    const at = path.getPointAtLength(path.getTotalLength() * 0.2);
    const screen = at.matrixTransform(path.getScreenCTM()!);
    return { x: screen.x, y: screen.y };
  });
  await page.mouse.move(spot.x, spot.y);
  await expect(page.getByTestId('line-label')).toContainText('Sender name');
  await page.mouse.down();
  await page.mouse.up();
  await page.mouse.move(5, 5);
  await page.getByRole('button', { name: 'Remove this variable' }).click();
  await expect(lines).toHaveCount(1);
});

test('a yes/no variable is compared as yes or no', async ({ page }) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const calls = await mockWorkflow(page, {
    nodes: [
      step('msg', 'start', { type: 'message' }),
      step(
        'cond',
        'condition',
        {
          cases: [
            {
              id: 'a',
              label: '',
              match: 'all',
              rules: [{ left: '{{ msg.text }}', op: 'contains', right: 'x' }],
            },
          ],
        },
        0,
        420,
      ),
      step('welcome', 'reply', { text: 'Hi' }, 0, 700),
    ],
    edges: [
      { from: 'msg', to: 'cond' },
      { from: 'cond', to: 'welcome', branch: 'a' },
    ],
  });
  await openEditor(page);
  const start = page.getByTestId('step-msg');
  await start.getByRole('button', { name: /more/i }).locator('svg').click();
  const port = page.getByTestId('out-msg-is_group');
  await expect(port.getByRole('img', { name: 'Yes/No' })).toBeVisible();
  await dragTo(
    page,
    port.locator('.react-flow__handle'),
    page
      .getByTestId('step-cond')
      .locator('[data-handleid="in:cases.0.rules.0.left"]'),
  );
  const rule = page.getByTestId('condition-rule');
  await expect(rule).toContainText('Yes/No');
  await expect(rule.getByRole('combobox')).toHaveText('is yes');
  await expect(rule.getByTestId('template-field')).toHaveCount(1);
  await rule.getByRole('combobox').click();
  await expect(page.getByRole('option')).toHaveText(['is yes', 'is no']);
  await page.getByRole('option', { name: 'is no' }).click();
  // One click empties a field, and undoing it keeps the choice just made.
  await rule.getByRole('button', { name: 'Clear' }).click();
  await expect(rule.getByTestId('template-field').first()).toHaveText('');
  await page.getByRole('button', { name: 'Undo' }).click();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect
    .poll(
      () =>
        (
          calls.saved?.graph.nodes.find((node) => node.id === 'cond')?.config
            .cases as { rules: object[] }[]
        )?.[0].rules[0],
    )
    .toEqual({ left: '{{ msg.is_group }}', op: 'is_false', right: '' });
});

test('the selected step has quick actions beside it', async ({ page }) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await mockWorkflow(page, twoFlows());
  await openEditor(page);
  const actions = page.getByTestId('step-actions');
  await expect(actions).toHaveCount(0);
  await page.getByTestId('step-answer').click({ position: { x: 100, y: 20 } });
  await page.waitForTimeout(700);
  const card = (await page.getByTestId('step-answer').boundingBox())!;
  const bar = (await actions.boundingBox())!;
  expect(bar.x).toBeGreaterThanOrEqual(card.x + card.width);
  await actions.getByRole('button', { name: 'Duplicate' }).click();
  await expect(page.getByTestId('step-reply_1')).toBeVisible();
  await expect(page.locator('.react-flow__edge-sequence')).toHaveCount(2);
  await actions.getByRole('button', { name: 'Delete step' }).click();
  await expect(page.getByTestId('step-reply_1')).toHaveCount(0);
  await page.getByTestId('step-answer').click({ position: { x: 100, y: 20 } });
  await actions.getByRole('button', { name: 'Disconnect' }).click();
  await expect(page.locator('.react-flow__edge-sequence')).toHaveCount(1);
  await actions.getByRole('button', { name: 'Test this flow' }).click();
  await expect(page.getByTestId('test-run')).toBeVisible();
});

test('long text stays readable and the details pane can be widened', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const graph = twoFlows();
  graph.nodes[2] = step(
    'answer',
    'http',
    {
      method: 'GET',
      url: `https://example.com/${'a-long-path/'.repeat(8)}?q={{ msg.text }}`,
    },
    0,
    300,
  );
  await mockWorkflow(page, graph);
  await openEditor(page);
  await page.getByTestId('step-answer').click({ position: { x: 100, y: 20 } });
  const field = page.getByTestId('step-panel').getByTestId('template-field');
  await expect(field).toBeVisible();
  const box = await field.evaluate((element) => ({
    hidden: element.scrollWidth - element.clientWidth,
    lines: element.clientHeight / 24,
  }));
  expect(box.hidden).toBeLessThanOrEqual(0);
  expect(box.lines).toBeGreaterThan(2);
  await page.waitForTimeout(600);
  const panel = page.getByTestId('step-panel');
  const before = (await panel.boundingBox())!;
  await page.mouse.move(before.x + 1, before.y + 300);
  await page.mouse.down();
  await page.mouse.move(before.x - 99, before.y + 300, { steps: 5 });
  await page.mouse.up();
  await expect
    .poll(async () => (await panel.boundingBox())!.width)
    .toBeGreaterThan(before.width + 80);
});

test('workflow sandbox sharing is opt-in and survives saving and reopening', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const calls = await mockWorkflow(page, twoFlows());
  await openEditor(page);
  const header = page.locator('header').first();
  const open = header.getByRole('button', { name: 'Workflow settings' });
  const save = header.getByRole('button', { name: 'Save', exact: true });
  const settings = page.getByTestId('workflow-settings');
  const toggle = settings.getByRole('switch', {
    name: 'Share this run’s sandbox',
  });
  await open.click();
  await expect(toggle).not.toBeChecked();
  await toggle.click();
  await expect(toggle).toBeChecked();
  await page.keyboard.press('Escape');
  await expect(settings).toBeHidden();
  await save.click();
  await expect.poll(() => calls.saved?.graph.share_sandbox).toBe(true);
  await page.reload();
  await expect(page.getByTestId('step-welcome')).toBeVisible();
  await open.click();
  await expect(toggle).toBeChecked();
  await toggle.click();
  await expect(toggle).not.toBeChecked();
  await page.keyboard.press('Escape');
  await expect(settings).toBeHidden();
  await save.click();
  await expect.poll(() => calls.saved?.graph.share_sandbox).toBeUndefined();
});

test('a workflow file cannot enable sandbox sharing on import', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const calls = await mockWorkflow(page, twoFlows());
  await openEditor(page);
  const graph = {
    nodes: [
      step('msg', 'start', { type: 'message' }),
      step('imported', 'reply', { text: 'Imported' }, 0, 300),
    ],
    edges: [{ from: 'msg', to: 'imported' }],
    share_sandbox: true,
  };
  await page.locator('input[type=file][accept*="json"]').setInputFiles({
    name: 'workflow.json',
    mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify({ graph })),
  });
  await expect(page.getByTestId('step-imported')).toBeVisible();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => calls.saved?.graph.nodes.length).toBe(2);
  expect(calls.saved?.graph).not.toHaveProperty('share_sandbox');
});

test('workflow viewers can inspect the canvas and history without saving or running', async ({
  page,
}) => {
  const viewer = makeWorkspaceEntry('workspace-viewer', 'Viewer', 'local');
  viewer.membership.role = 'viewer';
  viewer.permissions = ['workspace.view', 'resource.view'];
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [viewer],
  });
  await mockWorkflow(page, twoFlows());
  await openEditor(page);
  const header = page.locator('header').first();
  await expect(
    header.getByRole('button', { name: /^(Save|Test run|Edit with AI)$/ }),
  ).toHaveCount(0);
  await expect(page.getByTestId('workflow-template-chooser')).toHaveCount(0);
  await header.getByRole('tab').nth(1).click();
  await expect(page).toHaveURL(/tab=logs/);
  await expect(page.getByTestId('workflow-canvas')).toBeHidden();
});

test('workflow editors without runtime permission cannot change sandbox sharing', async ({
  page,
}) => {
  const workspace = makeWorkspaceEntry(
    'workspace-playwright',
    'Playwright Workspace',
    'local',
  );
  workspace.permissions = workspace.permissions.filter(
    (permission) => permission !== 'runtime.operate',
  );
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [workspace],
  });
  await mockWorkflow(page, { ...twoFlows(), share_sandbox: true });
  await openEditor(page);
  await page.getByRole('button', { name: 'Workflow settings' }).click();
  const toggle = page.getByRole('switch', { name: 'Share this run’s sandbox' });
  await expect(toggle).toBeChecked();
  await expect(toggle).toBeDisabled();
});

test('the canvas gets all the room below one bar', async ({ page }) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await mockWorkflow(page, twoFlows());
  await openEditor(page);
  const surface = (await page
    .locator('[data-slot="app-surface"]')
    .boundingBox())!;
  const canvas = (await page.getByTestId('workflow-canvas').boundingBox())!;
  expect(canvas.y - surface.y).toBeLessThan(52);
  expect(surface.y + surface.height - canvas.y - canvas.height).toBeLessThan(4);
  expect(surface.x + surface.width - canvas.x - canvas.width).toBeLessThan(4);
  // The name, the views and saving share the bar.
  const header = page.locator('header').first();
  await expect(header).toContainText('Community helper');
  await expect(header.getByRole('tab')).toHaveCount(2);
  await expect(header.getByRole('button', { name: 'Save' })).toBeVisible();
  await header.getByRole('button', { name: 'Workflow settings' }).click();
  await expect(page.getByTestId('workflow-settings')).toBeVisible();
  await page.keyboard.press('Escape');
  await header.getByRole('button', { name: 'More' }).click();
  await page.getByRole('menuitem', { name: 'Delete' }).click();
  await expect(page.getByRole('alertdialog')).toBeVisible();
  await page.getByRole('button', { name: 'Cancel' }).click();
  // The record view keeps its tabs and gets padding instead of the canvas.
  await header.getByRole('tab').nth(1).click();
  await expect(page.getByTestId('workflow-canvas')).toBeHidden();
  await expect(header.getByRole('tab')).toHaveCount(2);
});

test.describe('on a phone', () => {
  test.use({
    viewport: { width: 390, height: 780 },
    hasTouch: true,
    isMobile: true,
  });

  test('panes open below the canvas and ports connect by tapping', async ({
    page,
  }) => {
    await installLangBotApiMocks(page, { authenticated: true });
    await mockWorkflow(page, twoFlows());
    await openEditor(page);
    const canvas = page.getByTestId('workflow-canvas');
    const details = page.getByRole('button', { name: 'Step details' });
    const testRun = page.getByRole('button', { name: 'Test run', exact: true });
    const overflow = () =>
      page.evaluate(
        () => document.documentElement.scrollWidth - window.innerWidth,
      );
    const full = (await canvas.boundingBox())!;
    expect(full.height).toBeGreaterThan(640);
    expect(full.width).toBe(390);
    for (const name of ['Save', 'Workflow actions', 'More'])
      for (const control of await page
        .locator('header')
        .first()
        .getByRole('button', { name, exact: true })
        .all()) {
        const box = (await control.boundingBox())!;
        expect(box.x + box.width).toBeLessThanOrEqual(390);
      }

    // Tapping a port connects instead of opening the step.
    const lines = page.locator('.react-flow__edge-data');
    await expect(lines).toHaveCount(1);
    await page
      .getByTestId('step-msg')
      .locator('[data-handleid="out:sender_id"]')
      .tap();
    await expect(details).toHaveAttribute('aria-pressed', 'false');
    await page
      .getByTestId('step-answer')
      .locator('[data-handleid="in:text"]')
      .tap();
    await expect(lines).toHaveCount(2);

    await expect(details).toHaveAttribute('aria-pressed', 'true');
    await page.waitForTimeout(700);
    const above = (await canvas.boundingBox())!;
    const panel = (await page.getByTestId('step-panel').boundingBox())!;
    expect(above.width).toBeCloseTo(full.width, 0);
    expect(panel.y).toBeGreaterThanOrEqual(above.y + above.height - 1);
    const card = (await page.getByTestId('step-answer').boundingBox())!;
    expect(card.y).toBeGreaterThanOrEqual(above.y);
    expect(card.y).toBeLessThan(above.y + above.height);

    const actions = page.getByTestId('step-actions');
    await expect(actions).toBeInViewport({ ratio: 1 });
    const dock = (await actions.boundingBox())!;
    expect(dock.y).toBeGreaterThanOrEqual(above.y + above.height - 1);
    expect(dock.y + dock.height).toBeLessThanOrEqual(panel.y + 1);
    expect(card.y + card.height).toBeLessThanOrEqual(dock.y);
    await expect(page.getByTestId('add-start')).toBeInViewport({ ratio: 1 });
    await actions.getByRole('button', { name: 'Add the next step' }).tap();
    const search = page.getByPlaceholder('Search steps');
    await expect(search).toBeInViewport();
    await page.keyboard.press('Escape');
    await expect(search).toHaveCount(0);

    // One pane at a time.
    await testRun.tap();
    await expect(testRun).toHaveAttribute('aria-pressed', 'true');
    await expect(details).toHaveAttribute('aria-pressed', 'false');
    await testRun.tap();
    await page.waitForTimeout(400);
    expect((await canvas.boundingBox())!.height).toBeCloseTo(full.height, 0);
    expect(await overflow()).toBeLessThanOrEqual(0);
  });
});

test('Agent nodes no longer expose activity settings, including saved legacy configs', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const graph = {
    nodes: [
      step('start', 'start', {}, 0, 0),
      step(
        'agent',
        'agent',
        {
          agent: { runner: { id: '' }, activity: { 'activity-enabled': true } },
        },
        300,
        0,
      ),
      step('reply', 'reply', { text: 'done' }, 600, 0),
    ],
    edges: [
      { from: 'start', to: 'agent' },
      { from: 'agent', to: 'reply' },
    ],
  };
  await mockWorkflow(page, graph);
  await page.goto('/home/workflows?id=workflow-1');
  await page.getByTestId('step-agent').click({ position: { x: 100, y: 20 } });
  await expect(page.getByTestId('agent-activity-settings')).toHaveCount(0);
  await expect(
    page.getByRole('switch', { name: 'Enable activity notices' }),
  ).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: 'Activity notices', exact: true }),
  ).toHaveCount(0);
  await expect(page.getByTestId('step-reply')).toBeVisible();
  await page.reload();
  await page.getByTestId('step-agent').click({ position: { x: 100, y: 20 } });
  await expect(page.getByTestId('agent-activity-settings')).toHaveCount(0);
});

test('schedule targets and the send step pick chats, or keep a variable', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    sessionCandidates: [
      {
        bot_uuid: 'bot-a',
        bot_name: 'Support bot',
        platform: null,
        session: 'group_123',
        type: 'group',
        id: '123',
        display_name: null,
        last_sender_name: 'Cam',
        last_active: new Date().toISOString(),
        message_count: 5,
      },
      {
        bot_uuid: 'bot-b',
        bot_name: 'Ops bot',
        platform: null,
        session: 'person_77',
        type: 'person',
        id: '77',
        display_name: 'Bob',
        last_sender_name: null,
        last_active: new Date().toISOString(),
        message_count: 1,
      },
    ],
  });
  await page.route('**/api/v1/platform/bots', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          bots: [
            { uuid: 'bot-a', name: 'Support bot', adapter: 'x' },
            { uuid: 'bot-b', name: 'Ops bot', adapter: 'x' },
          ],
        },
      },
    }),
  );
  const calls = await mockWorkflow(page, {
    nodes: [
      step('tick', 'start', {
        type: 'schedule',
        cron: '0 9 * * *',
        bot_uuid: 'bot-a',
        targets: [{ type: 'group', id: 'legacy' }],
      }),
      step('welcome', 'send', { target_type: 'group', target_id: '' }, 0, 300),
    ],
    edges: [{ from: 'tick', to: 'welcome' }],
  });
  await openEditor(page);
  const panel = page.getByTestId('step-panel');
  const picker = page.getByTestId('session-picker');

  await page.getByTestId('step-tick').click({ position: { x: 100, y: 20 } });
  await expect(panel.getByTestId('session-list')).toContainText('group_legacy');
  await panel.getByRole('button', { name: 'Add chat' }).click();
  // Only the schedule's bot is offered.
  await expect(picker.getByRole('option')).toHaveCount(1);
  await picker.getByRole('option', { name: /Group 123/ }).click();
  await expect(panel.getByTestId('session-list')).toContainText('last: Cam');

  await page.getByTestId('step-welcome').click({ position: { x: 100, y: 20 } });
  await panel.getByRole('combobox', { name: 'To' }).click();
  // "Current bot" lists every bot's chats, grouped by bot.
  await expect(picker.getByText('Ops bot', { exact: true })).toBeVisible();
  await picker.getByRole('option', { name: /Bob/ }).click();
  await expect(panel.getByRole('combobox', { name: 'To' })).toContainText(
    'Bob',
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  const config = (id: string) =>
    calls.saved?.graph.nodes.find((node) => node.id === id)?.config;
  await expect
    .poll(() => config('welcome'))
    .toMatchObject({
      target_type: 'person',
      target_id: '77',
    });
  expect(config('tick')?.targets).toEqual([
    { type: 'group', id: 'legacy' },
    { type: 'group', id: '123' },
  ]);

  // A template target switches back to the variable editor.
  await panel.getByRole('button', { name: 'Use a variable' }).click();
  await expect(panel.getByTestId('template-field')).toHaveCount(2);
  await panel.getByRole('button', { name: 'Pick a chat' }).click();
  await expect(panel.getByTestId('template-field')).toHaveCount(1);
});

test('template filters clear the previous action and a phone-to-desktop resize keeps the canvas readable', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.setViewportSize({ width: 390, height: 844 });
  const start = step('start', 'start', { type: 'message' });
  await mockWorkflow(page, { nodes: [start], edges: [] });
  const item = {
    workflow_id: 'welcome',
    author: 'qa',
    name: 'welcome',
    label: { en_US: 'Welcome' },
    description: { en_US: 'Welcome a member' },
    version: 1,
    use_count: 4,
    summary: {
      triggers: ['message'],
      steps: ['reply'],
      step_count: 2,
      requirements: [],
      settings: [],
    },
  };
  let failDetail = true;
  await page.route('**/api/v1/space-share/workflows/library**', (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith('/qa/welcome')) {
      return route.fulfill({
        json: {
          code: 0,
          data: failDetail
            ? {}
            : {
                workflow: {
                  ...item,
                  graph: {
                    nodes: [
                      start,
                      step('welcome', 'reply', { text: 'Hello' }, 0, 205),
                    ],
                    edges: [{ from: 'start', to: 'welcome' }],
                  },
                },
              },
        },
      });
    }
    const workflows = url.searchParams.get('q') ? [] : [item];
    return route.fulfill({ json: { code: 0, data: { workflows } } });
  });
  await page.goto('/home/workflows?id=workflow-1');
  await page.getByTestId('workflow-market-browse').click();
  const dialog = page.getByTestId('workflow-library-dialog');
  const apply = dialog.getByTestId('workflow-market-use');
  await expect(dialog.getByRole('alert')).toBeVisible();
  await expect(apply).toHaveCount(0);
  failDetail = false;
  await dialog.getByRole('button', { name: 'Retry' }).click();
  await expect(apply).toBeEnabled();
  const search = dialog.getByTestId('workflow-market-search');
  await search.fill('unavailable');
  await expect(dialog.getByText('No templates found')).toBeVisible();
  await expect(apply).toHaveCount(0);
  await search.clear();
  await expect(apply).toBeEnabled();
  await page.setViewportSize({ width: 1440, height: 920 });
  const startNode = page.getByTestId('step-start');
  await expect
    .poll(() => startNode.evaluate((el) => el.getBoundingClientRect().left))
    .toBeGreaterThan(400);
  const scale = () =>
    startNode.evaluate(
      (el) => el.getBoundingClientRect().width / el.clientWidth,
    );
  expect(await scale()).toBeLessThan(1.05);
  await apply.click();
  await expect(page.getByTestId('step-welcome')).toBeInViewport();
  expect(await scale()).toBeLessThan(1.05);
});

test('a narrow workflow can jump to a named step and inspect replies supplied as message parts', async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 680 });
  await installLangBotApiMocks(page, { authenticated: true });
  const graph = twoFlows();
  graph.nodes[3] = step(
    'welcome',
    'reply',
    { content: [{ type: 'text', text: 'Welcome to the community!' }] },
    400,
    340,
  );
  await mockWorkflow(page, graph);
  await openEditor(page);
  const index = page.getByTestId('workflow-step-index');
  await expect(index).toBeInViewport({ ratio: 1 });
  await index.click();
  await page.getByTestId('workflow-jump-welcome').click();
  await expect(
    page.getByTestId('step-panel').getByTestId('template-field').first(),
  ).toHaveText('Welcome to the community!');
  await expect(page.getByTestId('step-welcome')).toBeInViewport();
});

test('a narrow data table lets users inspect columns and cancel row deletion', async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 680 });
  await installLangBotApiMocks(page, { authenticated: true });
  await mockWorkflow(page, twoFlows());
  let removed = 0;
  await page.route('**/api/v1/workflows/_/tables**', async (route) => {
    const url = new URL(route.request().url());
    if (route.request().method() === 'DELETE') removed++;
    const table = {
      uuid: 'inventory',
      name: 'Store stock',
      description: '',
      columns: [
        { key: 'product', label: 'Product', type: 'text' },
        { key: 'stock', label: 'In stock', type: 'number' },
        { key: 'date', label: 'Restock', type: 'date' },
      ],
    };
    await route.fulfill({
      json: {
        code: 0,
        data: url.pathname.endsWith('/rows/query')
          ? {
              total: 1,
              rows: [
                {
                  id: 'row-1',
                  values: { product: 'Mug', stock: 42, date: '2027-01-01' },
                },
              ],
            }
          : { tables: [table] },
      },
    });
  });
  await openEditor(page);
  await page
    .locator('header')
    .first()
    .getByRole('button', { name: 'More', exact: true })
    .click();
  await page.getByRole('menuitem', { name: 'Data tables' }).click();
  await page.getByRole('button', { name: 'Columns' }).click();
  const editor = page.getByRole('dialog').last();
  await expect(editor.locator('#table-name')).toHaveValue('Store stock');
  await expect(editor.locator('input[value="product"]')).toBeInViewport({
    ratio: 1,
  });
  await editor.getByRole('button', { name: 'Cancel' }).click();
  const row = page.getByRole('row').filter({ hasText: 'Mug' });
  await row.getByRole('button', { name: 'Edit' }).click();
  await expect(editor.locator('input[type="datetime-local"]')).toHaveValue(
    '2027-01-01T00:00',
  );
  await editor.getByRole('button', { name: 'Cancel' }).click();
  await row.getByRole('button', { name: 'Delete' }).click();
  const confirm = page.getByRole('alertdialog');
  await expect(confirm).toContainText('Mug');
  await confirm.getByRole('button', { name: 'Cancel' }).click();
  await expect(confirm).toHaveCount(0);
  expect(removed).toBe(0);
});
