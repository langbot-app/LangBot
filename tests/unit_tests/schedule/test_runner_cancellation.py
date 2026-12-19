"""A cancelled ledger entry must never cause a second scheduled invocation."""

import datetime as dt

import pytest
import sqlalchemy as sa

from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.agent.schedule_executor import AgentScheduledExecutor
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from langbot.pkg.platform.schedule_conversation import ConversationScheduledExecutor
from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.engine import SchedulerEngine
from tests.unit_tests.agent import test_orchestrator_integration as fixtures
from tests.unit_tests.schedule.test_conversation_schedule import AGENT, action, make_ap, route


clean_agent_state = fixtures.clean_agent_state


class CancellingRunner(fixtures.FakePluginConnector):
    async def run_runner(self, **kwargs):
        async for event in super().run_runner(**kwargs):
            yield {**event, 'run_id': kwargs['context']['run_id']}


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['conversation', 'agent'])
@pytest.mark.parametrize('terminal', ['run.cancelled', 'run.failed'])
async def test_cancelled_attempt_preserves_ledger_link_without_retry(clean_agent_state, kind, terminal):
    engine = clean_agent_state
    workspace = fixtures.TEST_CONTEXT.workspace_uuid
    async with engine.begin() as conn:
        await conn.execute(
            sa.insert(Workspace).values(
                uuid=workspace, instance_uuid=fixtures.TEST_CONTEXT.instance_uuid, name='Test', slug='test'
            )
        )
    data = (
        {'reason': 'stopped', 'cleanup_confirmed': True}
        if terminal == 'run.cancelled'
        else {'error': 'stopped', 'code': 'cancelled', 'retryable': False}
    )
    plugin = CancellingRunner(
        results=[
            {'type': 'message.completed', 'data': {'message': {'role': 'assistant', 'content': 'draft'}}},
            {'type': terminal, 'data': data},
        ]
    )
    agent = {**AGENT, 'config': {'runner': {'id': fixtures.RUNNER_ID}, 'runner_config': {fixtures.RUNNER_ID: {}}}}
    app = make_ap(bindings=[route('agent', agent['uuid'])], agent=agent)
    app.agent_run_orchestrator = AgentRunOrchestrator(
        fixtures.FakeApplication(plugin, engine), fixtures.FakeRegistry(fixtures.make_descriptor())
    )
    if kind == 'agent':
        executor = AgentScheduledExecutor(app)
        spec = {'type': kind, 'agent_uuid': agent['uuid'], 'prompt_template': 'Summarize'}
    else:
        executor = ConversationScheduledExecutor(app)
        spec = action()

    repo = SchedulerRepository(engine)
    now = dt.datetime(2026, 1, 1, 9)
    scheduler = SchedulerEngine(repo, clock=FakeClock(now))
    scheduler.registry.register(kind, executor)
    try:
        task = await repo.create_task(
            workspace,
            name='Cancellation',
            schedule_type='interval',
            interval_seconds=3600,
            action_type=kind,
            action_spec_json=spec,
            next_run_at=now,
            # The retry row is persisted before the timer starts. No wall-clock wait is needed.
            retry_policy_json={'max_attempts': 2, 'backoff_seconds': 60},
        )
        run = await repo.claim_due(
            workspace, task.uuid, task.schedule_version, now, now=now, next_run_at=now + dt.timedelta(hours=1)
        )
        await scheduler.execute_run(run, task)

        [invocation] = plugin.contexts
        ledger = await RunLedgerStore(engine).get_run(invocation['run_id'])
        assert ledger['status'] == 'cancelled'
        [attempt] = await repo.list_runs(workspace, task.uuid)
        assert (attempt.status, attempt.status_reason) == ('cancelled', 'runner_cancelled')
        assert attempt.agent_run_id == invocation['run_id']
        assert attempt.result_summary is None and not app.sent
        assert (await repo.get_task(workspace, task.uuid)).consecutive_failures == 0
    finally:
        await scheduler.shutdown()
