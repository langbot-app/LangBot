import { expect, test, Route } from '@playwright/test';

import {
  installLangBotApiMocks,
  buildExecutionList,
} from './fixtures/langbot-api';
import { buildConversationTurns } from '../../src/app/home/monitoring/utils/conversationTurns';
import {
  ErrorLog,
  LLMCall,
  MonitoringMessage,
  ToolCall,
} from '../../src/app/home/monitoring/types/monitoring';

const bot = {
  id: 'bot-monitoring',
  name: 'Monitoring Bot',
};

const pipeline = {
  id: 'pipeline-monitoring',
  name: 'Monitoring Pipeline',
};

function time(minute: number) {
  return new Date(`2026-07-02T10:${String(minute).padStart(2, '0')}:00Z`);
}

function message(
  id: string,
  role: 'user' | 'assistant',
  minute: number,
  content: string,
  sessionId = 'session-agent',
): MonitoringMessage {
  return {
    id,
    timestamp: time(minute),
    botId: bot.id,
    botName: bot.name,
    pipelineId: pipeline.id,
    pipelineName: pipeline.name,
    messageContent: content,
    sessionId,
    status: 'success',
    level: 'info',
    platform: role === 'user' ? 'person' : 'bot',
    userId: 'user-1',
    userName: 'Playwright User',
    runnerName: 'local-agent',
    variables: '{}',
    role,
  };
}

function llmCall(
  id: string,
  minute: number,
  messageId: string | undefined,
  input: number,
  output: number,
  duration: number,
  sessionId = 'session-agent',
): LLMCall {
  return {
    id,
    timestamp: time(minute),
    modelName: 'gpt-5.5',
    tokens: {
      input,
      output,
      total: input + output,
    },
    duration,
    status: 'success',
    botId: bot.id,
    botName: bot.name,
    pipelineId: pipeline.id,
    pipelineName: pipeline.name,
    sessionId,
    messageId,
  };
}

function errorLog(id: string, minute: number, messageId: string): ErrorLog {
  return {
    id,
    timestamp: time(minute),
    errorType: 'ToolExecutionError',
    errorMessage: 'Tool retry failed',
    botId: bot.id,
    botName: bot.name,
    pipelineId: pipeline.id,
    pipelineName: pipeline.name,
    sessionId: 'session-agent',
    messageId,
  };
}

function toolCall(
  id: string,
  minute: number,
  messageId: string | undefined,
  toolName: string,
  duration: number,
  sessionId = 'session-agent',
  status: 'success' | 'error' = 'success',
): ToolCall {
  return {
    id,
    timestamp: time(minute),
    toolName,
    toolSource: 'native',
    duration,
    status,
    botId: bot.id,
    botName: bot.name,
    pipelineId: pipeline.id,
    pipelineName: pipeline.name,
    sessionId,
    messageId,
    arguments: JSON.stringify({ query: toolName }),
    result: status === 'success' ? JSON.stringify({ ok: true }) : undefined,
    errorMessage: status === 'error' ? 'Tool failed' : undefined,
  };
}

function rawMessage(message: MonitoringMessage) {
  return {
    id: message.id,
    timestamp: message.timestamp.toISOString(),
    bot_id: message.botId,
    bot_name: message.botName,
    pipeline_id: message.pipelineId,
    pipeline_name: message.pipelineName,
    message_content: message.messageContent,
    session_id: message.sessionId,
    status: message.status,
    level: message.level,
    platform: message.platform,
    user_id: message.userId,
    user_name: message.userName,
    runner_name: message.runnerName,
    variables: message.variables,
    role: message.role,
  };
}

function rawLlmCall(call: LLMCall) {
  return {
    id: call.id,
    timestamp: call.timestamp.toISOString(),
    model_name: call.modelName,
    input_tokens: call.tokens.input,
    output_tokens: call.tokens.output,
    total_tokens: call.tokens.total,
    duration: call.duration,
    cost: call.cost,
    status: call.status,
    bot_id: call.botId,
    bot_name: call.botName,
    pipeline_id: call.pipelineId,
    pipeline_name: call.pipelineName,
    session_id: call.sessionId,
    error_message: call.errorMessage,
    message_id: call.messageId,
  };
}

function rawError(error: ErrorLog) {
  return {
    id: error.id,
    timestamp: error.timestamp.toISOString(),
    error_type: error.errorType,
    error_message: error.errorMessage,
    bot_id: error.botId,
    bot_name: error.botName,
    pipeline_id: error.pipelineId,
    pipeline_name: error.pipelineName,
    session_id: error.sessionId,
    stack_trace: error.stackTrace,
    message_id: error.messageId,
  };
}

function rawToolCall(call: ToolCall) {
  return {
    id: call.id,
    timestamp: call.timestamp.toISOString(),
    tool_name: call.toolName,
    tool_source: call.toolSource,
    duration: call.duration,
    status: call.status,
    bot_id: call.botId,
    bot_name: call.botName,
    pipeline_id: call.pipelineId,
    pipeline_name: call.pipelineName,
    session_id: call.sessionId,
    message_id: call.messageId,
    arguments: call.arguments,
    result: call.result,
    error_message: call.errorMessage,
  };
}

function monitoringScenario() {
  const messages = [
    message(
      'single-user',
      'user',
      1,
      'Standalone question with no reply',
      'session-single',
    ),
    message('agent-user-1', 'user', 10, 'Need deployment plan'),
    message('agent-assistant-1', 'assistant', 11, 'Agent step 1: inspect repo'),
    message('agent-assistant-2', 'assistant', 12, 'Agent step 2: run tests'),
    message(
      'agent-assistant-3',
      'assistant',
      13,
      'Final answer: deployment plan ready',
    ),
    message('agent-user-2', 'user', 20, 'Continue with rollback plan'),
    message('agent-assistant-4', 'assistant', 21, 'Rollback plan ready'),
  ];
  const llmCalls = [
    llmCall('agent-call-1', 10, 'agent-user-1', 100, 40, 120),
    llmCall('agent-call-2', 11, 'agent-user-1', 200, 60, 220),
    llmCall('agent-call-3', 12, 'agent-user-1', 300, 90, 260),
    llmCall('agent-call-4', 20, 'agent-user-2', 50, 25, 80),
  ];
  const errors = [errorLog('agent-error-1', 12, 'agent-user-1')];
  const toolCalls = [
    toolCall('agent-tool-1', 11, 'agent-user-1', 'repo_search', 90),
    toolCall('agent-tool-2', 12, 'agent-user-1', 'run_tests', 150),
    toolCall('agent-tool-3', 20, 'agent-user-2', 'rollback_lookup', 70),
  ];

  return {
    messages,
    llmCalls,
    toolCalls,
    errors,
  };
}

function rawMonitoringData() {
  const scenario = monitoringScenario();

  return {
    overview: {
      total_messages: scenario.messages.length,
      llm_calls: scenario.llmCalls.length,
      embedding_calls: 0,
      model_calls: scenario.llmCalls.length,
      success_rate: 100,
      active_sessions: 2,
    },
    messages: scenario.messages.map((item) => ({
      ...rawMessage(item),
      parent_message_id:
        item.role === 'assistant'
          ? item.id === 'agent-assistant-4'
            ? 'agent-user-2'
            : 'agent-user-1'
          : undefined,
    })),
    llmCalls: scenario.llmCalls.map(rawLlmCall),
    toolCalls: scenario.toolCalls.map(rawToolCall),
    embeddingCalls: [],
    sessions: [],
    errors: scenario.errors.map(rawError),
    totalCount: {
      messages: scenario.messages.length,
      llmCalls: scenario.llmCalls.length,
      toolCalls: scenario.toolCalls.length,
      embeddingCalls: 0,
      sessions: 0,
      errors: scenario.errors.length,
    },
  };
}

async function respond(route: Route, label: string) {
  const data = rawMonitoringData();
  data.messages = [
    {
      ...rawMessage(message(label, 'user', 10, label)),
      parent_message_id: undefined,
    },
  ];
  await route.fulfill({ json: { code: 0, data: buildExecutionList(data) } });
}

test.describe('monitoring request contracts', () => {
  test('shows failures instead of empty success and retries with auth and Workspace headers', async ({
    page,
  }) => {
    await installLangBotApiMocks(page, { authenticated: true });
    let failing = true;
    await page.route('**/api/v1/monitoring/executions?*', async (route) => {
      expect(route.request().headers().authorization).toBe(
        'Bearer playwright-token',
      );
      expect(route.request().headers()['x-workspace-id']).toBe(
        'workspace-playwright',
      );
      if (failing)
        await route.fulfill({
          status: 500,
          json: { code: 500, msg: 'fixture database unavailable' },
        });
      else await respond(route, 'Recovered monitoring');
    });
    await page.goto('/home/monitoring');
    await expect(
      page.getByText('Failed to load execution trace'),
    ).toBeVisible();
    await expect(page.getByText('No message records')).toHaveCount(0);
    failing = false;
    await page.getByRole('button', { name: 'Retry', exact: true }).click();
    await expect(
      page.getByText('Recovered monitoring', { exact: true }).first(),
    ).toBeVisible();
    await expect(page.getByRole('alert')).toHaveCount(0);
  });

  test('latest filter request wins over delayed data and delayed failures', async ({
    page,
  }) => {
    await installLangBotApiMocks(page, { authenticated: true });
    // StrictMode replays the initial effect in development. Match requests
    // by their actual time window so this also covers the production build.
    const daily: Route[] = [];
    const weekly: Route[] = [];
    await page.route('**/api/v1/monitoring/executions?*', (route) => {
      const params = new URL(route.request().url()).searchParams;
      const span =
        Date.parse(params.get('endTime')!) -
        Date.parse(params.get('startTime')!);
      if (span === 24 * 60 * 60 * 1000) daily.push(route);
      else if (span === 7 * 24 * 60 * 60 * 1000) weekly.push(route);
      else throw new Error('Unexpected monitoring window');
    });
    await page.goto('/home/monitoring');
    await expect.poll(() => daily.length).toBeGreaterThan(0);
    await page.locator('#monitoring-filter-time').click();
    await page.getByRole('option', { name: /Last 7 days/i }).click();
    await expect.poll(() => weekly.length).toBe(1);
    await respond(weekly[0], 'Latest filter data');
    // The message-turn view now lives behind its own tab.
    await expect(
      page.getByText('Latest filter data', { exact: true }).first(),
    ).toBeVisible();
    for (const route of daily.splice(0)) {
      await respond(route, 'Obsolete filter data');
    }
    await page.evaluate(
      () =>
        new Promise<void>((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
        ),
    );
    await expect(
      page.getByText('Latest filter data', { exact: true }).first(),
    ).toBeVisible();
    await page
      .getByRole('button', { name: 'Refresh Data', exact: true })
      .click();
    await expect.poll(() => weekly.length).toBe(2);
    await expect(
      page.getByText('Obsolete filter data', { exact: true }),
    ).toHaveCount(0);
    await page.locator('#monitoring-filter-time').click();
    await page.getByRole('option', { name: /Last 24 hours/i }).click();
    await expect.poll(() => daily.length).toBe(1);
    await respond(daily[0], 'Current result');
    await expect(
      page.getByText('Current result', { exact: true }).first(),
    ).toBeVisible();
    await weekly[1].fulfill({
      status: 500,
      json: { code: 500, msg: 'old failure' },
    });
    await expect(
      page.getByText('Current result', { exact: true }).first(),
    ).toBeVisible();
    await expect(page.getByRole('alert')).toHaveCount(0);
  });

  test('uses aggregate traffic rather than the sparse record page and discloses truncation', async ({
    page,
  }) => {
    const data = rawMonitoringData();
    data.totalCount.messages = 125;
    await installLangBotApiMocks(page, {
      authenticated: true,
      monitoringData: {
        ...data,
        traffic: {
          bucket: 'hour',
          truncated: true,
          points: [
            { timestamp: time(0).toISOString(), messages: 125, llm_calls: 77 },
            { timestamp: time(1).toISOString(), messages: 0, llm_calls: 0 },
          ],
        },
      },
    });
    await page.goto('/home/monitoring');
    await expect(
      page.getByText(
        'Showing 7 of 125 messages. Conversation traces may be incomplete.',
      ),
    ).toHaveCount(0);
    await expect(
      page.getByText('Traffic range truncated. Choose a shorter time range.'),
    ).toBeVisible();
    const chart = page.locator('.recharts-wrapper');
    await expect(chart).toHaveCount(1);
    await chart
      .locator(':scope > .recharts-surface')
      .hover({ position: { x: 70, y: 100 } });
    await expect(chart.locator('.recharts-tooltip-wrapper')).toContainText(
      '125',
    );
    await expect(chart.locator('.recharts-tooltip-wrapper')).toContainText(
      '77',
    );
  });

  test('does not invent traffic totals when aggregation is unavailable', async ({
    page,
  }) => {
    await installLangBotApiMocks(page, {
      authenticated: true,
      monitoringData: rawMonitoringData(),
    });
    await page.goto('/home/monitoring');
    await expect(
      page.getByText('Traffic aggregation unavailable'),
    ).toBeVisible();
    await expect(page.locator('.recharts-wrapper')).toHaveCount(0);
  });
});

test.describe('monitoring conversation turn grouping', () => {
  test('does not reassign explicitly linked activity outside the visible page', () => {
    const turns = buildConversationTurns(
      [message('visible', 'user', 10, 'Visible turn')],
      [llmCall('older-call', 11, 'off-page', 10, 5, 40)],
      [errorLog('older-error', 11, 'off-page')],
      [toolCall('older-tool', 11, 'off-page', 'search', 40)],
    );
    expect(turns[0].llmCalls).toEqual([]);
    expect(turns[0].toolCalls).toEqual([]);
    expect(turns[0].errors).toEqual([]);
  });

  test('does not assign unlinked activity before the first visible turn', () => {
    const turns = buildConversationTurns(
      [message('visible', 'user', 10, 'Visible turn')],
      [llmCall('older-call', 1, undefined, 10, 5, 40)],
      [{ ...errorLog('older-error', 1, ''), messageId: undefined }],
      [toolCall('older-tool', 1, undefined, 'search', 40)],
    );
    expect(turns[0].llmCalls).toEqual([]);
    expect(turns[0].toolCalls).toEqual([]);
    expect(turns[0].errors).toEqual([]);
  });

  test('isolates same-session messages and activity by bot identity', () => {
    const first = message('first', 'user', 1, 'Bot one');
    const other = {
      ...message('other', 'user', 2, 'Bot two'),
      botId: 'other-bot',
    };
    const reply = message('reply', 'assistant', 3, 'Bot one reply');
    const turns = buildConversationTurns(
      [first, other, reply],
      [llmCall('call', 3, undefined, 10, 5, 40)],
      [errorLog('error', 3, first.id)],
      [toolCall('tool', 3, undefined, 'search', 40)],
    );
    const own = turns.find((turn) => turn.id === first.id)!;
    expect(own.assistantMessages.map((item) => item.id)).toEqual(['reply']);
    expect(own.llmCalls.map((item) => item.id)).toEqual(['call']);
    expect(own.toolCalls.map((item) => item.id)).toEqual(['tool']);
    expect(turns.find((turn) => turn.id === other.id)?.totalTokens).toBe(0);
  });

  test('keeps a single user message as one observable turn', () => {
    const userOnly = message(
      'single-user-only',
      'user',
      1,
      'No answer yet',
      'session-user-only',
    );

    const turns = buildConversationTurns([userOnly], [], []);

    expect(turns).toHaveLength(1);
    expect(turns[0].id).toBe(userOnly.id);
    expect(turns[0].userMessage?.messageContent).toBe('No answer yet');
    expect(turns[0].assistantMessages).toHaveLength(0);
    expect(turns[0].llmCalls).toHaveLength(0);
    expect(turns[0].totalTokens).toBe(0);
  });

  test('groups multi-step agent execution and multiple replies into one user turn', () => {
    const scenario = monitoringScenario();
    const turns = buildConversationTurns(
      scenario.messages,
      scenario.llmCalls,
      scenario.errors,
      scenario.toolCalls,
    );

    const agentTurn = turns.find((turn) => turn.id === 'agent-user-1');

    expect(agentTurn).toBeTruthy();
    expect(agentTurn?.userMessage?.messageContent).toBe('Need deployment plan');
    expect(
      agentTurn?.assistantMessages.map((item) => item.messageContent),
    ).toEqual([
      'Agent step 1: inspect repo',
      'Agent step 2: run tests',
      'Final answer: deployment plan ready',
    ]);
    expect(agentTurn?.llmCalls).toHaveLength(3);
    expect(agentTurn?.toolCalls).toHaveLength(2);
    expect(agentTurn?.errors).toHaveLength(1);
    expect(agentTurn?.totalTokens).toBe(790);
    expect(agentTurn?.totalDuration).toBe(600);
    expect(agentTurn?.totalToolDuration).toBe(240);
  });

  test('starts a new turn for each later user message in the same session', () => {
    const firstUser = message('same-session-user-1', 'user', 1, 'First');
    const firstReply = message(
      'same-session-reply-1',
      'assistant',
      2,
      'First reply',
    );
    const secondUser = message('same-session-user-2', 'user', 3, 'Second');
    const secondReply = message(
      'same-session-reply-2',
      'assistant',
      4,
      'Second reply',
    );

    const turns = buildConversationTurns(
      [firstUser, firstReply, secondUser, secondReply],
      [
        llmCall('same-session-call-1', 1, firstUser.id, 10, 5, 40),
        llmCall('same-session-call-2', 3, secondUser.id, 20, 10, 50),
      ],
      [],
    );

    expect(turns.map((turn) => turn.id)).toEqual([
      'same-session-user-2',
      'same-session-user-1',
    ]);
    expect(
      turns[0].assistantMessages.map((item) => item.messageContent),
    ).toEqual(['Second reply']);
    expect(
      turns[1].assistantMessages.map((item) => item.messageContent),
    ).toEqual(['First reply']);
  });

  test('attaches calls without message ids by session time', () => {
    const user = message('fallback-user', 'user', 1, 'Use session fallback');
    const assistant = message(
      'fallback-assistant',
      'assistant',
      2,
      'Fallback reply',
    );
    const call = llmCall('fallback-call', 2, undefined, 25, 5, 70);

    const turns = buildConversationTurns([user, assistant], [call], []);

    expect(turns).toHaveLength(1);
    expect(turns[0].llmCalls).toHaveLength(1);
    expect(turns[0].llmCalls[0].id).toBe(call.id);
    expect(turns[0].totalTokens).toBe(30);
  });

  test('attaches tool calls without message ids by session time', () => {
    const user = message('tool-fallback-user', 'user', 1, 'Use tool fallback');
    const assistant = message(
      'tool-fallback-assistant',
      'assistant',
      2,
      'Tool fallback reply',
    );
    const call = toolCall(
      'tool-fallback-call',
      2,
      undefined,
      'memory_lookup',
      45,
    );

    const turns = buildConversationTurns([user, assistant], [], [], [call]);

    expect(turns).toHaveLength(1);
    expect(turns[0].toolCalls).toHaveLength(1);
    expect(turns[0].toolCalls[0].id).toBe(call.id);
    expect(turns[0].totalToolDuration).toBe(45);
  });

  test('replaces the messages tab with full execution inputs, deliveries and calls', async ({
    page,
  }) => {
    await installLangBotApiMocks(page, {
      authenticated: true,
      monitoringData: rawMonitoringData(),
    });
    await page.goto('/home/monitoring');
    await expect(
      page.getByRole('tab', { name: 'Message Records' }),
    ).toHaveCount(0);
    await page
      .getByRole('button')
      .filter({ hasText: 'Need deployment plan' })
      .click();
    const sheet = page.getByRole('dialog');
    await expect(
      sheet.getByRole('heading', { name: /Event \/ input\s*1$/ }),
    ).toBeVisible();
    await expect(
      sheet.getByText('Need deployment plan', { exact: true }).first(),
    ).toBeVisible();
    await expect(
      sheet.getByRole('heading', { name: /Delivery records\s*3$/ }),
    ).toBeVisible();
    await expect(
      sheet.getByText('Final answer: deployment plan ready').first(),
    ).toBeVisible();
    await sheet.getByRole('tab', { name: /^Model calls/ }).click();
    await expect(sheet.getByText('gpt-5.5').first()).toBeVisible();
    await expect(
      sheet.getByRole('tab', { name: /^Model calls\s*3$/ }),
    ).toBeVisible();
    await sheet.getByRole('tab', { name: /^Tool calls/ }).click();
    await expect(
      sheet.locator('span.break-all').filter({ hasText: /^repo_search$/ }),
    ).toBeVisible();
    // Errors are always expanded above the trigger, not behind a disclosure.
    await expect(
      sheet.getByRole('heading', { name: /^Errors\s*1$/ }),
    ).toBeVisible();
    await expect(
      sheet.getByText('Tool retry failed').filter({ visible: true }).first(),
    ).toBeVisible();
    await sheet.getByRole('tab', { name: /^Conversation context/ }).click();
    await expect(
      sheet.getByText('Rollback plan ready').filter({ visible: true }),
    ).toBeVisible();
    await expect(
      sheet.getByRole('tab', { name: /^Conversation context\s*6$/ }),
    ).toBeVisible();
  });
});
