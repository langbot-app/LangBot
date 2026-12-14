"""Exercise Host admission and keep legacy Agent bindings compatible."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.agent.runner.concurrency import AgentConcurrency
from langbot.pkg.agent.runner.config_resolver import RunnerConfigResolver
from langbot.pkg.agent.runner.errors import RunnerExecutionError
from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.schedule_executor import AgentScheduledExecutor
from langbot.pkg.platform.botmgr import RuntimeBot
from langbot.pkg.agent.runner.host_models import AgentEventEnvelope
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.api.http.service.agent import AgentService
from langbot.pkg.workflow.agents import run_agent
from langbot_plugin.api.entities.builtin.runner.delivery import DeliveryContext
from langbot_plugin.api.entities.builtin.runner.input import AgentInput

from .test_orchestrator_integration import (
    FakeApplication,
    FakePluginConnector,
    FakeRegistry,
    TEST_CONTEXT,
    make_descriptor,
    clean_agent_state,  # noqa: F401
)


def agent_config():
    runner_id = 'plugin:langbot-team/LocalAgent/default'
    return {'runner': {'id': runner_id}, 'runner_config': {runner_id: {}}}


@pytest.mark.parametrize('limit', [-1, 65, True, 2.5, '2', None])
def test_invalid_concurrency_never_coerced(limit):
    with pytest.raises(ValueError, match='max_concurrent_runs'):
        RunnerConfigResolver.resolve_agent_config({**agent_config(), 'max_concurrent_runs': limit})


@pytest.mark.parametrize('limit', [None, 0, 1, 64])
def test_platform_and_scheduled_agent_bindings_share_saved_cap(limit):
    config = agent_config()
    if limit is not None:
        config['max_concurrent_runs'] = limit
    agent = {'uuid': 'test-id', 'kind': 'agent', 'config': config}
    scheduled = AgentScheduledExecutor._binding(agent, agent['uuid'])
    bot = RuntimeBot._agent_product_to_binding(agent, {}, 'message.received', 'bot-a')
    assert bot.agent_id == scheduled.agent_id == agent['uuid']
    assert bot.max_concurrent_runs == scheduled.max_concurrent_runs == (limit or 0)


@pytest.mark.asyncio
async def test_fifo_isolated_by_workspace_and_agent_and_cancellation_after_grant():
    gate = AgentConcurrency()
    a = ExitStack()
    b = ExitStack()
    c = ExitStack()
    with a, b, c:
        assert a.enter_context(gate.reserve('w', 'one', 'a', 1)).done()
        wait_b = b.enter_context(gate.reserve('w', 'one', 'b', 1))
        wait_c = c.enter_context(gate.reserve('w', 'one', 'c', 1))
        assert not wait_b.done() and not wait_c.done()
        with gate.reserve('w', 'two', 'd', 1) as d, gate.reserve('other', 'one', 'e', 1) as e:
            assert d.done() and e.done()
        a.close()
        assert wait_b.done() and not wait_c.done()
        b.close()
        assert wait_c.done()
    assert not gate._pools and not gate._pending


@pytest.mark.asyncio
async def test_legacy_unlimited_and_live_limit_changes():
    gate = AgentConcurrency()
    with gate.reserve('w', 'a', 'first', 0), gate.reserve('w', 'a', 'second', 0) as second:
        assert second.done()
        with gate.reserve('w', 'a', 'third', 1) as third:
            assert not third.done()
            with gate.reserve('w', 'a', 'fourth', 3) as fourth:
                assert third.done() and not fourth.done()
            assert fourth.cancelled()
    assert not gate._pools and not gate._pending


@pytest.mark.asyncio
async def test_cancellation_and_timeout_return_queue_slots():
    gate = AgentConcurrency()
    runner = SimpleNamespace(id='runner')
    orchestrator = SimpleNamespace(_remaining_deadline_seconds=lambda _: -1)

    async def wait():
        with gate.reserve('w', 'a', 'cancel', 1) as fut:
            await asyncio.wait({fut})

    with gate.reserve('w', 'a', 'first', 1):
        task = asyncio.create_task(wait())
        await asyncio.sleep(0)
        item = {'run_id': 'cancel', 'status': 'running'}
        assert gate.visible_run(item)['status'] == 'queued' and item['status'] == 'running'
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert gate.visible_run(item)['status'] == 'running'
        with gate.reserve('w', 'a', 'deadline', 1) as fut:
            with pytest.raises(RunnerExecutionError, match='deadline'):
                await AgentRunOrchestrator._wait_for_agent(orchestrator, fut, 'deadline', runner, {}, None)
    assert not gate._pools and not gate._pending


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_workflow_and_schedule_share_real_admission_and_visible_wait(clean_agent_state, cancel):  # noqa: F811
    entered = asyncio.Event()
    release = asyncio.Event()
    queued = asyncio.Event()
    notices = []
    run_ids = []

    class BlockingConnector(FakePluginConnector):
        async def run_runner(self, plugin_author, plugin_name, runner_name, context):
            self.contexts.append(context)
            entered.set()
            await release.wait()
            yield {
                'type': 'message.completed',
                'sequence': 1,
                'data': {'message': {'role': 'assistant', 'content': 'done'}},
            }
            yield {'type': 'run.completed', 'sequence': 2, 'data': {'finish_reason': 'stop'}}

    async def observe(event):
        if event['type'] == 'run.progress':
            notices.append(event['data']['stage'])
            queued.set()

    connector = BlockingConnector()
    ap = FakeApplication(connector, clean_agent_state)
    ap.agent_run_orchestrator = AgentRunOrchestrator(ap, FakeRegistry(make_descriptor()))
    config = {**agent_config(), 'max_concurrent_runs': 1}
    agent = {'uuid': 'a', 'kind': 'agent', 'config': config}
    service = AgentService(ap)
    service.get_agent = AsyncMock(return_value=agent)
    runtime = SimpleNamespace(envelope=None, platform_session=None, test=True, execution_context=TEST_CONTEXT)
    event = AgentEventEnvelope(
        event_id='schedule:job',
        event_type='schedule.triggered',
        source='scheduler',
        workspace_id=TEST_CONTEXT.workspace_uuid,
        input=AgentInput(text='second'),
        delivery=DeliveryContext(surface='test'),
    )
    binding = AgentScheduledExecutor._binding(agent, 'a')

    async def scheduled():
        return [
            x
            async for x in ap.agent_run_orchestrator.run(
                event,
                binding,
                adapter_context={
                    '_execution_context': TEST_CONTEXT,
                    '_result_observer': observe,
                    '_on_run_created': run_ids.append,
                },
            )
        ]

    first = asyncio.create_task(
        run_agent(
            ap,
            runtime,
            {},
            config=config,
            text='first',
            deliver=False,
            use_history=False,
            step_id='step',
            processor_id='a',
        )
    )
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 5)
        second = asyncio.create_task(scheduled())
        await asyncio.wait_for(queued.wait(), 5)
        assert len(connector.contexts) == 1
        run_id = run_ids[0]
        store = RunLedgerStore(clean_agent_state)
        assert (await store.get_run(run_id))['status'] == 'running'
        listed = await service.get_processor_runs(TEST_CONTEXT, 'a')
        assert sorted(r['status'] for r in listed['items']) == ['queued', 'running']
        trace = await service.get_processor_run_events(TEST_CONTEXT, 'a', run_id)
        assert trace['run']['status'] == 'queued' and trace['run']['status_reason'] == 'agent_concurrency_limit'
        if cancel:
            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second
            assert (await store.get_run(run_id))['status'] == 'cancelled'
            assert len(connector.contexts) == 1
        else:
            release.set()
            assert await first == 'done'
            assert [x.content for x in await second] == ['done']
            assert notices == ['agent_queued', 'agent_admitted']
            trace = await service.get_processor_run_events(TEST_CONTEXT, 'a', run_id)
            assert trace['run']['status'] == 'completed'
            assert [item['sequence'] for item in trace['items']] == [1, 2]
    finally:
        release.set()
        await asyncio.gather(*(t for t in (first, second) if t), return_exceptions=True)
    assert not ap.agent_run_orchestrator.concurrency._pools
