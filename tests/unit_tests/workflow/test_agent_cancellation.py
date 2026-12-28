"""Synchronous workflow steps must not use or replay a cancelled Agent turn."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from langbot.pkg.agent.runner.errors import RunnerExecutionError
from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.workflow import access
from langbot.pkg.workflow.flow import execute_flow
from langbot.pkg.workflow.runtime import WorkflowRuntime
from tests.unit_tests.agent import test_orchestrator_integration as fixtures
from tests.unit_tests.workflow.test_agents import START, line, node, run

clean_agent_state = fixtures.clean_agent_state
AGENT = {'runner': {'id': fixtures.RUNNER_ID}, 'runner_config': {fixtures.RUNNER_ID: {}}}


@pytest.mark.parametrize(
    'terminal',
    [
        {'type': 'run.cancelled', 'data': {'reason': 'stopped', 'cleanup_confirmed': True}},
        {'type': 'run.failed', 'data': {'error': 'stopped', 'code': 'cancelled', 'retryable': False}},
    ],
)
@pytest.mark.parametrize('saved', [False, True])
async def test_cancelled_agent_discards_pending_reply_without_retry(clean_agent_state, terminal, saved):
    engine = clean_agent_state
    context = replace(fixtures.TEST_CONTEXT, bot_uuid='bot')
    async with engine.begin() as conn:
        await conn.execute(
            sa.insert(Workspace).values(
                uuid=context.workspace_uuid, instance_uuid=context.instance_uuid, name='Test', slug='test'
            )
        )
    plugin = fixtures.FakePluginConnector(
        results=[
            {'type': 'message.completed', 'data': {'message': {'role': 'assistant', 'content': 'draft'}}},
            terminal,
        ]
    )
    app = fixtures.FakeApplication(plugin, engine)
    app.agent_service = SimpleNamespace(get_agent=AsyncMock(return_value={'kind': 'agent', 'config': AGENT}))
    app.agent_run_orchestrator = AgentRunOrchestrator(app, fixtures.FakeRegistry(fixtures.make_descriptor()))
    runtime = WorkflowRuntime(context, workflow_uuid='wf', run_id='flow')
    if saved:
        step = node('a', 'call', target_type='agent', target_uuid='saved', deliver='reply', on_error='continue')
    else:
        step = node('a', 'agent', agent=AGENT, input='{{ start.text }}', retry=1)
    graph = line(START, step, node('r', 'reply', text='[{{ a.text }}]'))

    steps, error = await execute_flow(
        graph,
        {'text': 'hi'},
        ap=app,
        runtime=runtime,
        memory={},
        save_memory=None,
        history=[],
        models=set(),
        targets=None,
    )

    assert plugin.contexts, (steps, error)
    [invocation] = plugin.contexts
    ledger = await RunLedgerStore(engine).get_run(invocation['run_id'])
    assert ledger['status'] == 'cancelled'
    assert steps[1]['status'] == 'failed' and steps[1]['error']
    if saved:
        assert error is None and steps[1]['outputs']['text'] == ''
        assert [str(reply) for reply in runtime.replies] == ['[]']
    else:
        assert error and len(steps) == 2
        assert not runtime.replies


async def test_agent_still_retries_transient_runner_failures(monkeypatch):
    from langbot.pkg.workflow import flow

    monkeypatch.setattr(flow.asyncio, 'sleep', AsyncMock())
    runtime = WorkflowRuntime(fixtures.TEST_CONTEXT)
    invoke = AsyncMock(side_effect=[RunnerExecutionError('runner', 'busy', retryable=True), {'text': 'ok'}])
    monkeypatch.setattr(access, 'invoke', invoke)
    graph = line(START, node('a', 'agent', agent=AGENT, input='hi', retry=1))
    steps, error = await run(graph, runtime=runtime)
    assert error is None and steps[-1]['outputs']['text'] == 'ok'
    assert invoke.await_count == 2
