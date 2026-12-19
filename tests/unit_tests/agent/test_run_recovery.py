"""Durable steering and Host retry/resume acceptance tests."""

import time
from pathlib import Path
import asyncio
from unittest.mock import AsyncMock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from langbot.pkg.agent.runner.event_log_store import EventLogStore
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.agent.runner.run_journal import AgentRunJournal
from langbot.pkg.agent.runner.session_registry import get_session_registry
from langbot.pkg.plugin import agent_state_actions
from tests.unit_tests.agent.conftest import make_resources
from tests.unit_tests.agent.test_orchestrator_integration import (
    FakeApplication,
    FakePluginConnector,
    FakeRegistry,
    make_descriptor,
    make_query,
)
from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.host_models import AgentEventEnvelope
from langbot.pkg.core.taskmgr import AsyncTaskManager


@pytest.fixture
async def clean_agent_state(tmp_path):
    from sqlalchemy.ext.asyncio import create_async_engine
    from langbot.pkg.entity.persistence.base import Base
    from langbot.pkg.agent.runner.persistent_state_store import reset_persistent_state_store

    registry = get_session_registry()
    reset_persistent_state_store()
    # Recovery reads and the background worker must not share one in-memory connection.
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "lifecycle.sqlite"}')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        for session in await registry.list_active_runs():
            await registry.unregister(session['run_id'])
        reset_persistent_state_store()
        await engine.dispose()


class ActionHost:
    def __init__(self, engine):
        self.actions = {}
        self.ap = SimpleNamespace(
            logger=Mock(),
            persistence_mgr=SimpleNamespace(get_db_engine=lambda: engine),
        )
        agent_state_actions.register(self)

    def action(self, name):
        def register(fn):
            self.actions[name.value] = fn
            return fn

        return register


def secured_host(ap, *, workspace_id, plugin_identity):
    from langbot_plugin.entities.io.context import InstallationBinding
    from langbot.pkg.entity.persistence.plugin import PluginSetting
    from langbot.pkg.plugin.handler import RuntimeConnectionHandler

    binding = InstallationBinding(
        instance_uuid='instance-test',
        workspace_uuid=workspace_id,
        placement_generation=1,
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=1,
        artifact_digest='a' * 64,
    )
    author, name = plugin_identity.split('/')
    setting = PluginSetting(
        workspace_uuid=workspace_id,
        installation_uuid=binding.installation_uuid,
        plugin_author=author,
        plugin_name=name,
        enabled=True,
        runtime_revision=1,
        artifact_digest=binding.artifact_digest,
        permission_declaration={'workspace_operations': [], 'capabilities': []},
        permission_grants={'workspace_operations': [], 'capabilities': []},
    )
    ap.persistence_mgr.execute_async = AsyncMock(return_value=Mock(first=Mock(return_value=(setting,))))
    ap.workspace_service = SimpleNamespace(get_execution_binding=AsyncMock(return_value=binding))
    host = RuntimeConnectionHandler(Mock(), AsyncMock(return_value=True), ap)
    host.register_installation_binding(binding, plugin_author=author, plugin_name=name)
    return host, binding


async def setup_steering(engine, run_id='run'):
    registry = get_session_registry()
    await registry.register(
        run_id=run_id,
        runner_id='plugin:test/runner/default',
        query_id=1,
        plugin_identity='test/runner',
        resources=make_resources(),
        available_apis={'steering_pull': True, 'steering_ack': True},
        conversation_id='conv',
        bot_id='bot',
        workspace_id='ws',
    )
    item = {
        'claimed_run_id': run_id,
        'runner_id': 'plugin:test/runner/default',
        'event': {'event_id': 'followup', 'event_type': 'message.received', 'source': 'platform'},
        'input': {'text': 'apply this follow-up once'},
        'conversation': {'conversation_id': 'conv', 'bot_id': 'bot', 'workspace_id': 'ws'},
    }
    await registry.enqueue_steering(run_id, item)
    store = EventLogStore(engine)
    await store.append_event(
        event_id='followup',
        event_type='message.received',
        source='platform',
        conversation_id='conv',
        bot_id='bot',
        workspace_id='ws',
        run_id=run_id,
        runner_id='plugin:test/runner/default',
        input_json=item['input'],
        metadata={'steering': {'status': 'queued'}},
    )
    return registry, store, ActionHost(engine)


def pending_args():
    return dict(conversation_id='conv', runner_id='plugin:test/runner/default', bot_id='bot', workspace_id='ws')


@pytest.mark.asyncio
async def test_old_client_pull_is_not_replayed_after_success(clean_agent_state):
    registry, store, h = await setup_steering(clean_agent_state)
    # Actual old SDK/plugin request: no claim flag and no acknowledgement API.
    response = await h.actions['steering_pull']({'run_id': 'run', 'caller_plugin_identity': 'test/runner'})
    assert response.code == 0 and len(response.data['items']) == 1
    session = await registry.unregister('run')
    await AgentRunJournal(h.ap).write_steering_dropped_audits(
        session['steering_queue'], 'run', 'plugin:test/runner/default'
    )
    pending = await store.list_pending_steering(**pending_args())
    assert pending == [], 'Successful old-client input is queued again for the next run'


@pytest.mark.asyncio
async def test_recovery_finds_pending_after_200_completed_inputs(clean_agent_state):
    store = EventLogStore(clean_agent_state)
    for n in range(201):
        await store.append_event(
            event_id=f'event-{n}',
            event_type='message.received',
            source='platform',
            conversation_id='conv',
            bot_id='bot',
            workspace_id='ws',
            runner_id='plugin:test/runner/default',
            metadata={'steering': {'status': 'acknowledged' if n < 200 else 'queued'}},
        )
    pending = await store.list_pending_steering(**pending_args())
    assert [row['event_id'] for row in pending] == ['event-200']


@pytest.mark.asyncio
async def test_ack_is_durable_before_success_and_can_be_retried(clean_agent_state, monkeypatch):
    registry, store, h = await setup_steering(clean_agent_state)
    args = {'run_id': 'run', 'caller_plugin_identity': 'test/runner'}
    response = await h.actions['steering_pull']({**args, 'claim': True})
    delivery_id = response.data['items'][0]['delivery_id']
    original = EventLogStore.acknowledge_steering_deliveries

    async def database_unavailable(*a, **kw):
        raise RuntimeError('injected database write failure')

    monkeypatch.setattr(EventLogStore, 'acknowledge_steering_deliveries', database_unavailable)
    first = await h.actions['steering_ack']({**args, 'delivery_ids': [delivery_id]})
    assert first.code != 0
    monkeypatch.setattr(EventLogStore, 'acknowledge_steering_deliveries', original)
    second = await h.actions['steering_ack']({**args, 'delivery_ids': [delivery_id]})
    pending = await store.list_pending_steering(**pending_args())
    assert pending == [], (
        f'ACK responses first={first.model_dump()} second={second.model_dump()}, '
        f'but durable pending={[r["event_id"] for r in pending]}'
    )


@pytest.mark.asyncio
async def test_repeated_ack_does_not_requeue_durably_acknowledged_input(clean_agent_state):
    registry, store, h = await setup_steering(clean_agent_state)
    args = {'run_id': 'run', 'caller_plugin_identity': 'test/runner'}
    response = await h.actions['steering_pull']({**args, 'claim': True})
    delivery_id = response.data['items'][0]['delivery_id']
    await h.actions['steering_ack']({**args, 'delivery_ids': [delivery_id]})
    second = await h.actions['steering_ack']({**args, 'delivery_ids': [delivery_id]})
    assert second.code == 0
    assert await store.list_pending_steering(**pending_args()) == []


@pytest.mark.asyncio
async def test_cancelled_result_retains_cleanup_ack_in_history(clean_agent_state):
    connector = FakePluginConnector(
        results=[{'type': 'run.cancelled', 'data': {'reason': 'stop', 'cleanup_confirmed': True}}]
    )
    ap = FakeApplication(connector, clean_agent_state)
    runner = AgentRunOrchestrator(ap, FakeRegistry(make_descriptor()))
    assert [message async for message in runner.run_from_query(make_query())] == []
    run = await RunLedgerStore(clean_agent_state).get_run(connector.contexts[0]['run_id'])
    assert run['status'] == 'cancelled'
    events, *_ = await RunLedgerStore(clean_agent_state).page_run_events(run_id=run['run_id'])
    assert events[0]['data']['cleanup_confirmed'] is True


@pytest.mark.asyncio
@pytest.mark.parametrize('admin', [False, True])
async def test_late_cancel_ack_replay_preserves_authorization_and_audit(clean_agent_state, admin):
    from langbot.pkg.plugin import runner_actions

    host = ActionHost(clean_agent_state)
    runner_actions.register(host)
    host.ap.instance_config = SimpleNamespace(data={'runner': {'admin_plugins': {'test/ops': ['agent_run:admin']}}})
    store = RunLedgerStore(clean_agent_state)
    await store.create_run(
        run_id='cancelled',
        queue_name='external',
        event_id=None,
        binding_id=None,
        runner_id='runner',
        authorization={
            'plugin_identity': 'test/runner',
            'available_apis': {'run_cancel_ack': True, 'run_retry': True, 'run_cancel': True},
        },
    )
    await store.request_cancel(run_id='cancelled')
    await store.finalize_run(run_id='cancelled', status='cancelled')
    ack = host.actions['run_cancel_ack']
    target = {'target_run_id': 'cancelled'}
    if admin:
        target['caller_plugin_identity'] = 'test/ops'
    else:
        target.update(run_id='cancelled', caller_plugin_identity='test/runner')
    data = {**target, 'reason': 'stopped', 'cleanup_confirmed': True}
    denied = await ack({**data, 'caller_plugin_identity': 'test/other'})
    assert denied.code != 0
    assert (await store.page_run_events(run_id='cancelled'))[0] == []
    first = await ack(data)
    replay = await ack(data)
    assert first.code == replay.code == 0
    assert first.data['metadata'] == replay.data['metadata']
    denied = await ack({**data, 'caller_plugin_identity': 'test/other'})
    assert denied.code != 0
    events, *_ = await store.page_run_events(run_id='cancelled')
    assert [e['type'] for e in events] == (['run.cancel_ack', 'admin.run_cancel_ack'] if admin else ['run.cancel_ack'])
    if admin:
        assert events[1]['data'] == {
            'action': 'run_cancel_ack',
            'caller_plugin_identity': 'test/ops',
            'permission': 'agent_run:admin',
            'target_run_id': 'cancelled',
            'detail': {'cleanup_confirmed': True},
        }

    requeued = await host.actions['run_retry'](target)
    assert requeued.code == 0 and requeued.data['status'] == 'queued'
    assert requeued.data['metadata']['retry_count'] == 1
    assert (await ack(data)).code != 0
    requested = await host.actions['run_cancel'](target)
    assert requested.code == 0 and requested.data['cancel_requested_at'] is not None
    attempt = requested.data['metadata']['retry_count']
    for supplied in ({}, {'expected_retry_count': 0}, {'expected_retry_count': attempt + 1}):
        rejected = await ack({**data, **supplied})
        assert rejected.code != 0 and 'expected_retry_count' in rejected.message
        assert 'cancel_ack' not in (await store.get_run('cancelled'))['metadata']
    new_data = {**target, 'reason': 'second cleanup', 'expected_retry_count': attempt}
    second = await ack(new_data)
    assert second.code == 0 and second.data['metadata']['cancel_ack']['reason'] == 'second cleanup'
    assert (await ack({**data, 'expected_retry_count': 0})).code != 0
    assert (await ack(new_data)).data['metadata'] == second.data['metadata']
    history, *_ = await store.page_run_events(run_id='cancelled')
    assert [h['data']['reason'] for h in history if h['type'] == 'run.cancel_ack'] == ['stopped', 'second cleanup']


@pytest.mark.asyncio
async def test_external_queue_retry_clears_expired_deadline(clean_agent_state):
    store = RunLedgerStore(clean_agent_state)
    expired = int(time.time()) - 60
    await store.create_run(
        run_id='expired', event_id='event', binding_id='binding', runner_id='runner', deadline_at=expired
    )
    await store.finalize_run(run_id='expired', status='timeout')
    retried = await store.retry_run(run_id='expired')
    assert retried['status'] == 'queued'
    assert retried['deadline_at'] is None


@pytest.mark.asyncio
async def test_usage_survives_disconnect(clean_agent_state):
    connector = FakePluginConnector()

    async def run_runner(**kwargs):
        connector.contexts.append(kwargs['context'])
        yield {
            'type': 'run.progress',
            'data': {'progress': 50},
            'usage': {'prompt_tokens': 7, 'completion_tokens': 3, 'total_tokens': 10},
        }
        raise ConnectionError('injected transport disconnect')

    connector.run_runner = run_runner
    ap = FakeApplication(connector, clean_agent_state)
    runner = AgentRunOrchestrator(ap, FakeRegistry(make_descriptor()))
    with pytest.raises(Exception):
        async for _ in runner.run_from_query(make_query()):
            pass
    run = await RunLedgerStore(clean_agent_state).get_run(connector.contexts[0]['run_id'])
    assert run['status'] == 'failed'
    assert run['usage']['total_tokens'] == 10


@pytest.mark.asyncio
async def test_recovery_does_not_deliver_same_input_to_two_active_runs(clean_agent_state):
    registry, store, h = await setup_steering(clean_agent_state, run_id='dead-source')
    await registry.unregister('dead-source')
    descriptor = make_descriptor()
    descriptor.capabilities.steering = True
    # Recovery queries exactly the descriptor's runner id.
    descriptor.id = 'plugin:test/runner/default'
    event = AgentEventEnvelope(
        event_id='new-event',
        event_type='message.received',
        source='platform',
        conversation_id='conv',
        bot_id='bot',
        workspace_id='ws',
        input={'text': 'new request'},
        delivery={'surface': 'test'},
    )
    orchestrator = AgentRunOrchestrator(h.ap, FakeRegistry(descriptor))
    for run_id in ['new-A', 'new-B']:
        await registry.register(
            run_id=run_id,
            runner_id=descriptor.id,
            query_id=1,
            plugin_identity='test/runner',
            resources=make_resources(),
        )
        recovered = await orchestrator._load_recoverable_steering(event=event, descriptor=descriptor, run_id=run_id)
        await registry.restore_steering(run_id, recovered)
    first = await registry.pull_steering('new-A', claim=True)
    second = await registry.pull_steering('new-B', claim=True)
    assert len(first) + len(second) == 1, [item['event']['event_id'] for item in first + second]


@pytest.mark.asyncio
@pytest.mark.parametrize(('leased', 'fail_followup'), [(False, False), (True, False), (True, True)])
async def test_actual_localagent_and_sdk_do_not_replay_processed_followup(
    clean_agent_state, monkeypatch, leased, fail_followup
):
    from langbot_plugin.api.entities.builtin.provider.message import LLMInvokeResult, Message
    from langbot_plugin.api.entities.builtin.runner.context import RunnerContext
    from langbot_plugin.api.proxies.runner import RunnerAPIProxy

    localagent = Path(__file__).resolve().parents[3] / 'plugins/Runner/LocalAgent'
    monkeypatch.syspath_prepend(str(localagent))
    from pkg.agent_core import AgentLoop, LangBotContextHooks, LangBotModelAdapter, LangBotToolExecutor
    from pkg.agent_core.langbot import LangBotSteeringPuller
    from pkg.context_pipeline import ContextBudget, ContextCompactor

    registry, store, h = await setup_steering(clean_agent_state)
    h, binding = secured_host(h.ap, workspace_id='ws', plugin_identity='test/runner')

    class CoreActionBridge:
        async def call_action(self, action, data, timeout=15, **kwargs):
            token = h._current_action_context.set(binding)
            try:
                response = await h.actions[action.value](data)
            finally:
                h._current_action_context.reset(token)
            assert response.code == 0, response.message
            return response.data

    ctx = RunnerContext.model_validate(
        {
            'run_id': 'run',
            'trigger': {'type': 'message.received'},
            'event': {'event_id': 'trigger', 'event_type': 'message.received', 'source': 'platform'},
            'input': {'text': 'hi'},
            'delivery': {'surface': 'test'},
            'runtime': {},
            'context': {'available_apis': {'steering_pull': True, 'steering_ack': leased}},
            'resources': make_resources(),
        }
    )
    proxy = RunnerAPIProxy(ctx, CoreActionBridge())
    # Pulling a lease is not completion. Let the real loop apply the input and
    # verify recovery after the model either succeeds or fails on that turn.
    replies = [
        LLMInvokeResult(message=Message(role='assistant', content='first reply')),
        RuntimeError('provider unavailable')
        if fail_followup
        else LLMInvokeResult(message=Message(role='assistant', content='done')),
    ]
    invoke = AsyncMock(spec=RunnerAPIProxy.invoke_llm_with_usage, side_effect=replies)
    model = SimpleNamespace(invoke_llm_with_usage=invoke)
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(model),
        tool_executor=LangBotToolExecutor(proxy, set()),
        model_ids=['model'],
        messages=[Message(role='user', content='hi')],
        tools=[],
        streaming=False,
        max_tool_iterations=1,
        hooks=LangBotContextHooks(
            ContextCompactor(ContextBudget(), token_counter=SimpleNamespace(count=AsyncMock(return_value=10))),
            steering_puller=LangBotSteeringPuller(proxy),
        ),
    )
    events = [event async for event in loop.run()]
    assert invoke.await_count == 2
    assert invoke.await_args.kwargs['messages'][-1].content == 'apply this follow-up once'
    assert events[-1].type == ('run_failed' if fail_followup else 'agent_end')
    session = await registry.unregister('run')
    await AgentRunJournal(h.ap).write_steering_dropped_audits(
        session['steering_queue'], 'run', 'plugin:test/runner/default'
    )
    pending = await store.list_pending_steering(**pending_args())
    if fail_followup:
        assert [item['event_id'] for item in pending] == ['followup']
    else:
        assert pending == [], 'Actual LocalAgent + new SDK leaves the consumed message queued again'


@pytest.mark.asyncio
@pytest.mark.parametrize('authorized', [False, True])
async def test_secured_steering_ack_checks_persistent_authorization(clean_agent_state, authorized):
    registry, store, host = await setup_steering(clean_agent_state)
    host, binding = secured_host(host.ap, workspace_id='ws', plugin_identity='test/runner')
    token = host._current_action_context.set(binding)
    try:
        pulled = await host.actions['steering_pull']({'run_id': 'run', 'claim': True})
        assert pulled.code == 0, pulled.message
        delivery_id = pulled.data['items'][0]['delivery_id']
        await registry.unregister('run')
        authorization = {
            'workspace_id': 'ws',
            'conversation_id': 'conv',
            'plugin_identity': 'test/runner',
            'available_apis': {'steering_ack': authorized},
        }
        ledger = RunLedgerStore(clean_agent_state)
        await ledger.create_run(
            run_id='run',
            event_id='trigger',
            binding_id='binding',
            runner_id='plugin:test/runner/default',
            workspace_id='ws',
            deadline_at=time.time() - 1,
            authorization=authorization,
        )
        await ledger.finalize_run(run_id='run', status='cancelled')
        response = await host.actions['steering_ack']({'run_id': 'run', 'delivery_ids': [delivery_id]})
        if authorized:
            assert response.code == 0, response.message
            assert response.data == {'acknowledged': [delivery_id], 'unknown': []}
            assert await store.list_pending_steering(**pending_args()) == []
        else:
            assert response.code != 0 and 'not authorized' in response.message
    finally:
        host._current_action_context.reset(token)


class _RecoveryBridge:
    def __init__(self, host, binding):
        self.host = host
        self.binding = binding

    async def call_action(self, action, data, timeout=15, **kwargs):
        token = self.host._current_action_context.set(self.binding)
        try:
            response = await self.host.actions[action.value](data)
        finally:
            self.host._current_action_context.reset(token)
        assert response.code == 0, response.message
        return response.data


@pytest.mark.asyncio
@pytest.mark.parametrize('resume', [False, True])
@pytest.mark.parametrize('platform', ['telegram', 'discord'])
@pytest.mark.parametrize('quote_origin', [False, True])
async def test_sdk_recovery_dispatches_new_attempt_and_preserves_source(
    clean_agent_state, resume, platform, quote_origin
):
    from langbot_plugin.api.entities.builtin.runner.context import RunnerContext
    from langbot_plugin.api.proxies.runner import RunnerAPIProxy

    if not hasattr(RunnerAPIProxy, 'run_retry'):
        pytest.skip('Requires the in-tree lifecycle SDK')

    descriptor = make_descriptor()
    descriptor.raw_manifest = {'metadata': {'supports_resume': True}}
    connector = FakePluginConnector(
        results=[
            {'type': 'tool.call.started', 'data': {'tool_call_id': 'done', 'tool_name': 'fixture', 'parameters': {}}},
            {
                'type': 'tool.call.completed',
                'data': {'tool_call_id': 'done', 'tool_name': 'fixture', 'result': {'done': True}},
            },
            {'type': 'run.failed', 'data': {'error': 'interrupted', 'retryable': True}},
        ]
    )
    ap = FakeApplication(connector, clean_agent_state)
    ap.logger = Mock()
    orchestrator = AgentRunOrchestrator(ap, FakeRegistry(descriptor))
    ap.agent_run_orchestrator = orchestrator
    from langbot_plugin.api.entities.builtin.platform import events, entities, message
    from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes

    query = make_query()
    query.launcher_type = LauncherTypes.GROUP
    query.launcher_id = '-100#77' if platform == 'telegram' else '789'
    query.sender_id = '456'
    query.session.launcher_type = query.launcher_type
    query.session.launcher_id = query.launcher_id
    query.session.sender_id = query.sender_id
    query.message_chain = message.MessageChain(
        [message.Source(id='10', time=query.message_chain[0].time), message.Plain(text='hello')]
    )
    query.message_event = events.MessageReceivedEvent(
        message_id='10',
        sender=entities.User(id='456'),
        chat_type='group',
        chat_id=query.launcher_id,
        message_chain=query.message_chain,
    ).to_legacy_event()
    if platform == 'telegram':
        from tests.unit_tests.platform.test_telegram_eba_adapter import make_adapter

        adapter = make_adapter()
        transport = AsyncMock(return_value=SimpleNamespace(message_id=91))
        adapter.bot = SimpleNamespace(send_message=transport)
    else:
        from tests.unit_tests.platform.test_discord_eba_adapter import make_adapter

        adapter = make_adapter()
        transport = AsyncMock(return_value=SimpleNamespace(id=91))
        channel = SimpleNamespace(id=789, send=transport)
        adapter.bot = SimpleNamespace(get_guild=Mock(return_value=None), get_channel=Mock(return_value=channel))
        query.message_event.source_platform_object = SimpleNamespace(channel=channel)
    query.adapter = adapter
    with pytest.raises(Exception, match='interrupted'):
        async for _ in orchestrator.run_from_query(query):
            pass
    source_context = connector.contexts[0]
    source_id = source_context['run_id']
    await RunLedgerStore(clean_agent_state).finalize_run(
        run_id=source_id,
        status='failed',
        metadata={
            'processor_id': 'untrusted-processor',
            'processor_type': 'event_processor',
            'replay_event': {'input': {'text': 'untrusted replacement'}},
        },
    )
    ap.workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(
            return_value=SimpleNamespace(
                instance_uuid='instance-test', workspace_uuid='workspace-test', placement_generation=1
            )
        )
    )
    config = query.pipeline_config
    config['safety'] = {'content-filter': {'check-sensitive-words': True, 'scope': 'output-msg'}}
    config['output'] = {
        'force-delay': {'min': 0, 'max': 0},
        'misc': {'at-sender': True, 'quote-origin': quote_origin, 'track-function-calls': False},
    }
    ap.pipeline_service = SimpleNamespace(
        get_pipeline=AsyncMock(
            return_value={
                'uuid': 'pipeline_001',
                'workspace_uuid': 'workspace-test',
                'name': 'Recovery contract',
                'config': config,
                'stages': ['MessageProcessor', 'PostContentFilterStage', 'ResponseWrapper', 'SendResponseBackStage'],
                'extensions_preferences': {
                    'enable_all_skills': False,
                    'skills': ['demo'],
                    'enable_all_plugins': False,
                    'plugins': [{'author': 'langbot-team', 'name': 'LocalAgent'}],
                    'workspace_operations': ['pipeline.list'],
                    'allowed_platform_tools': ['platform_send_message'],
                },
            }
        )
    )

    async def platform_resources(execution_context, event, selected_names, operations, interaction_enabled=True):
        del execution_context
        from langbot.pkg.agent.runner.platform_tools import (
            PRESENT_INTERACTIVE_CARD_TOOL,
            build_platform_tool_resources,
        )

        if not interaction_enabled:
            selected_names = [name for name in selected_names if name != PRESENT_INTERACTIVE_CARD_TOOL]
        resources, capabilities = build_platform_tool_resources(event, selected_names, operations)
        catalog = [
            {
                'name': item['tool_name'],
                'description': item['description'],
                'human_desc': item['description'],
                'parameters': item['parameters'],
                'source': item['source'],
                'source_id': item['source_id'],
            }
            for item in resources
        ]
        return catalog, capabilities

    async def execute_tool(name, parameters, query, source_ref=None):
        del source_ref
        from langbot.pkg.agent.runner.platform_tools import execute_platform_tool

        return await execute_platform_tool(
            ap,
            query._execution_context,
            query._agent_run_session,
            name,
            parameters,
        )

    ap.tool_mgr = SimpleNamespace(
        get_resolved_tool_catalog=AsyncMock(return_value=[]),
        get_platform_tool_resources=AsyncMock(side_effect=platform_resources),
        execute_func_call=execute_tool,
    )
    ap.bot_mgr = SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter)))
    ap.platform_mgr = ap.bot_mgr
    from langbot.pkg.pipeline.pipelinemgr import PipelineManager
    from langbot.pkg.pipeline.stage import PipelineStage
    from langbot.pkg.pipeline.cntfilter.cntfilter import ContentFilterStage
    from langbot.pkg.pipeline.wrapper.wrapper import ResponseWrapper
    from langbot.pkg.pipeline.respback.respback import SendResponseBackStage
    from langbot_plugin.api.entities.context import EventContext

    class UnusedProcessor(PipelineStage):
        async def process(self, query, stage_name):
            raise AssertionError('Recovery must not execute the MessageProcessor twice')

    from langbot.pkg.message_policy import schema as policy_schema
    from langbot.pkg.message_policy.manager import MessagePolicyManager

    # Since the message policy refactor, output and safety settings live on the
    # bot route that the migration derives from this legacy pipeline config.
    ap.message_policy_mgr = MessagePolicyManager(ap)
    _, route_override = policy_schema.split_legacy_config(config)
    route_policy = await ap.message_policy_mgr.compile(policy_schema.resolve_policy(None, route_override))
    ap.message_policy_mgr.get_runtime = AsyncMock(return_value=route_policy)

    ap.pipeline_mgr = PipelineManager(ap)
    ap.pipeline_mgr.stage_dict = {
        'MessageProcessor': UnusedProcessor,
        'PostContentFilterStage': ContentFilterStage,
        'ResponseWrapper': ResponseWrapper,
        'SendResponseBackStage': SendResponseBackStage,
    }
    ap.sensitive_meta = SimpleNamespace(data={'words': ['recovered'], 'mask': '*', 'mask_word': 'MASKED'})
    ap.sess_mgr = SimpleNamespace(get_session=AsyncMock(side_effect=lambda execution_query: execution_query.session))

    async def emit_event(event, bound_plugins):
        assert bound_plugins is None
        assert event.response_text == 'MASKED'
        event.reply_message_chain = message.MessageChain([message.Plain(text='wrapped:' + event.response_text)])
        return EventContext.from_event(event)

    connector.emit_event = emit_event
    ap.event_loop = asyncio.get_running_loop()
    ap.instance_config = SimpleNamespace(data={})
    ap.task_mgr = AsyncTaskManager(ap)
    h, binding = secured_host(ap, workspace_id='workspace-test', plugin_identity='langbot-team/LocalAgent')
    from sqlalchemy.ext.asyncio import AsyncSession
    from langbot.pkg.api.application.api import ApplicationAPI

    setting = ap.persistence_mgr.execute_async.return_value.first.return_value[0]
    setting.permission_declaration = {'workspace_operations': ['pipeline.list'], 'capabilities': ['bot.message.send']}
    setting.permission_grants = {'workspace_operations': ['pipeline.list'], 'capabilities': ['bot.message.send']}
    async with AsyncSession(clean_agent_state, expire_on_commit=False) as session:
        session.add(setting)
        await session.commit()

    async def execute_async(statement):
        async with AsyncSession(clean_agent_state) as session:
            return await session.execute(statement)

    ap.persistence_mgr.execute_async = execute_async
    ap.application_api = ApplicationAPI(ap)
    connector.runner_installations = AsyncMock(return_value=(setting, []))
    connector._binding_from_setting = lambda context, setting: binding
    connector._runtime_handler = lambda: h

    ctx = RunnerContext.model_validate(source_context)
    ctx.runtime.deadline_at = time.time() - 1
    api = RunnerAPIProxy(ctx, _RecoveryBridge(h, binding))
    connector.results = [
        {'type': 'message.completed', 'data': {'message': {'role': 'assistant', 'content': 'recovered'}}},
        {'type': 'run.completed', 'data': {'finish_reason': 'stop'}},
    ]
    connector.delay = 0.2
    run_runner = connector.run_runner

    async def reply_then_run(plugin_author, plugin_name, runner_name, context):
        recovered_api = RunnerAPIProxy(RunnerContext.model_validate(context), _RecoveryBridge(h, binding))
        active_bot = ap.platform_mgr.get_bot_by_uuid.return_value
        ap.platform_mgr.get_bot_by_uuid.return_value = SimpleNamespace(adapter=object())
        try:
            with pytest.raises(AssertionError, match='no longer active'):
                async with recovered_api.reply_stream() as reply:
                    await reply.update('must not be delivered')
        finally:
            ap.platform_mgr.get_bot_by_uuid.return_value = active_bot
        assert transport.await_count == 0
        async with recovered_api.reply_stream() as reply:
            await reply.update('explicit recovery reply')
        await recovered_api.call_tool('event_reply', {'text': 'recovered tool reply'})
        async for result in run_runner(plugin_author, plugin_name, runner_name, context):
            yield result

    connector.run_runner = reply_then_run
    if resume:
        child = await api.run_resume(from_sequence=3)
        repeated = await api.run_resume(from_sequence=3)
    else:
        child = await api.run_retry()
        repeated = await api.run_retry()
    assert child.run_id != source_id
    assert repeated.run_id == child.run_id
    assert len(ap.task_mgr.tasks) == 1
    await asyncio.wait_for(ap.task_mgr.tasks[0].task, 3)
    store = RunLedgerStore(clean_agent_state)
    assert (await store.get_run(source_id))['status'] == 'failed'
    recovered = await store.get_run(child.run_id)
    assert recovered['status'] == 'completed'
    assert recovered['deadline_at'] > time.time()
    if resume:
        assert (await api.run_resume(from_sequence=3)).run_id == child.run_id
        assert len(connector.contexts) == 2
    request = connector.contexts[-1]['runtime']['metadata']['recovery']
    assert request['source_run_id'] == source_id
    assert request['mode'] == ('resume' if resume else 'retry')
    assert len(request['events']) == (3 if resume else 0)
    assert connector.contexts[-1]['input']['text'] == source_context['input']['text']
    assert ap.pipeline_service.get_pipeline.call_args.args[1] == 'pipeline_001'
    assert transport.await_count == 3
    explicit = transport.call_args_list[0].kwargs
    assert explicit.get('text', explicit.get('content')) == 'explicit recovery reply'
    tool_reply = transport.call_args_list[1].kwargs
    assert tool_reply.get('text', tool_reply.get('content')) == 'recovered tool reply'
    sent = transport.call_args_list[2].kwargs
    text = sent['text'] if platform == 'telegram' else sent['content']
    assert 'wrapped:MASKED' in text and 'recovered' not in text
    if platform == 'telegram':
        assert sent['chat_id'] == -100 and sent['message_thread_id'] == 77
        assert sent.get('reply_to_message_id') == (10 if quote_origin else None)
    else:
        if quote_origin:
            assert sent['reference'].message_id == 10 and sent['reference'].channel_id == 789
        else:
            assert sent.get('reference') is None
        assert '<@456>' in text
    resources = connector.contexts[-1]['resources']
    assert [operation['id'] for operation in resources['workspace_operations']] == ['pipeline.list']
    assert 'platform_send_message' in {tool['tool_name'] for tool in resources['tools']}
    assert ap.pipeline_mgr.pipelines == [], 'Recovery must not replace the published Pipeline runtime'
    events, *_ = await store.page_run_events(run_id=source_id)
    assert [e['type'] for e in events] == ['tool.call.started', 'tool.call.completed', 'run.failed']


@pytest.mark.asyncio
async def test_resume_keeps_ancestor_checkpoints_and_rejects_stale_cursor(clean_agent_state):
    from langbot.pkg.agent.runner.run_recovery import _resume_events

    store = RunLedgerStore(clean_agent_state)
    inherited = [
        {'type': 'tool.call.started', 'data': {'tool_call_id': 'committed'}},
        {'type': 'tool.call.completed', 'data': {'tool_call_id': 'committed', 'result': {'ok': True}}},
    ]
    await store.create_run(
        run_id='second',
        event_id='event',
        binding_id='binding',
        runner_id='runner',
        authorization={'recovery_checkpoint': inherited},
    )
    await store.append_event(run_id='second', sequence=1, event_type='run.failed', data={'error': 'disconnect'})
    events, sequence = await _resume_events(store, 'second', 1)
    assert sequence == 1
    assert events[:2] == inherited
    with pytest.raises(ValueError, match='latest committed'):
        await _resume_events(store, 'second', 0)


@pytest.mark.asyncio
async def test_resume_refuses_tool_with_unknown_effects(clean_agent_state):
    from langbot.pkg.agent.runner.run_recovery import _resume_events

    store = RunLedgerStore(clean_agent_state)
    await store.create_run(run_id='unfinished', event_id='event', binding_id='binding', runner_id='runner')
    await store.append_event(
        run_id='unfinished', sequence=1, event_type='tool.call.started', data={'tool_call_id': 'unknown'}
    )
    with pytest.raises(ValueError, match='no committed completion'):
        await _resume_events(store, 'unfinished', 1)


# ---------------------------------------------------------------------------
# dispatch_recovery characterization (standalone Agent RuntimeBot & error paths)
# ---------------------------------------------------------------------------


def _make_recovery_event_snapshot(
    *,
    event_id: str = 'evt-src-1',
    event_type: str = 'message.received',
    workspace_id: str = 'workspace-test',
    bot_id: str = 'bot-1',
    surface: str = 'platform',
    reply_target: dict | None = None,
    input_payload: dict | None = None,
) -> dict:
    return {
        'event_id': event_id,
        'event_type': event_type,
        'source': 'platform' if surface == 'platform' else 'debug',
        'workspace_id': workspace_id,
        'bot_id': bot_id,
        'conversation_id': 'conv-1',
        'input': input_payload if input_payload is not None else {'text': 'hello standalone'},
        'delivery': {
            'surface': surface,
            'supports_streaming': True,
            'reply_target': reply_target,
        },
    }


def _make_standalone_agent_record(
    *,
    agent_uuid: str = 'agent-001',
    kind: str = 'agent',
    runner_id: str = 'plugin:langbot-team/LocalAgent/default',
    allowed_tools: list[str] | None = None,
    allowed_workspace_operations: list[str] | None = None,
) -> dict:
    config: dict = {
        'runner': {'id': runner_id},
        'runner_config': {runner_id: {}} if runner_id else {},
    }
    if allowed_tools is not None:
        config['allowed_tools'] = allowed_tools
    if allowed_workspace_operations is not None:
        config['allowed_workspace_operations'] = allowed_workspace_operations
    return {
        'uuid': agent_uuid,
        'kind': kind,
        'config': config,
    }


async def _seed_source_run(
    engine,
    *,
    run_id: str = 'source-run-1',
    status: str = 'failed',
    workspace_id: str = 'workspace-test',
    bot_id: str = 'bot-1',
    binding_id: str = 'bot:bot-1:evb-orig',
    runner_id: str = 'plugin:langbot-team/LocalAgent/default',
    agent_id: str | None = 'agent-001',
    authorization: dict | None = None,
) -> dict:
    store = RunLedgerStore(engine)
    await store.create_run(
        run_id=run_id,
        event_id='evt-src-1',
        binding_id=binding_id,
        runner_id=runner_id,
        workspace_id=workspace_id,
        bot_id=bot_id,
        agent_id=agent_id,
        authorization=authorization,
    )
    if status != 'running':
        await store.finalize_run(run_id=run_id, status=status)
    return await store.get_run(run_id)


def _make_recovery_app(
    engine,
    *,
    descriptor=None,
    agent_record=None,
    bot=None,
    pipeline_record=None,
    orchestrator_results=None,
):
    descriptor = descriptor or make_descriptor()
    connector = FakePluginConnector(results=orchestrator_results or [])
    ap = FakeApplication(connector, engine)
    ap.logger = Mock()
    ap.event_loop = asyncio.get_running_loop()
    ap.instance_config = SimpleNamespace(data={})
    ap.task_mgr = AsyncTaskManager(ap)
    ap.workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(
            return_value=SimpleNamespace(
                instance_uuid='instance-test',
                workspace_uuid='workspace-test',
                placement_generation=1,
            )
        )
    )
    ap.agent_service = SimpleNamespace(get_agent=AsyncMock(return_value=agent_record))
    ap.pipeline_service = SimpleNamespace(get_pipeline=AsyncMock(return_value=pipeline_record))
    ap.bot_mgr = SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=bot))
    ap.platform_mgr = ap.bot_mgr
    ap.agent_run_orchestrator = SimpleNamespace(
        registry=FakeRegistry(descriptor),
        binding_resolver=Mock(),
        run=Mock(),
    )
    return ap


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('processor_kind', 'event_type', 'expected_streaming', 'expected_reply', 'expected_interactions'),
    [
        ('agent', 'message.received', True, True, True),
        ('event_processor', 'group.member_joined', False, False, False),
    ],
)
async def test_dispatch_recovery_standalone_agent_uses_runtime_bot_binding_and_preserves_source(
    clean_agent_state,
    processor_kind,
    event_type,
    expected_streaming,
    expected_reply,
    expected_interactions,
):
    """Non-pipeline recovery resolves RuntimeBot._agent_product_to_binding, keeps source binding_id, and runs without output_pipeline."""
    from langbot.pkg.agent.runner.run_recovery import dispatch_recovery

    descriptor = make_descriptor()
    descriptor.raw_manifest = {'metadata': {'supports_resume': True}}
    snapshot = _make_recovery_event_snapshot(
        event_type=event_type,
        reply_target={'target_type': 'person', 'target_id': 'u-42', 'message_id': 'm-1'},
    )
    source = await _seed_source_run(
        clean_agent_state,
        run_id=f'src-{processor_kind}',
        status='failed',
        binding_id='persisted-binding-id',
        runner_id=descriptor.id,
        agent_id='agent-001',
        authorization={
            'processor_type': processor_kind,
            'processor_id': 'agent-001',
            'recovery_event': snapshot,
        },
    )
    agent_record = _make_standalone_agent_record(
        agent_uuid='agent-001',
        kind=processor_kind,
        runner_id=descriptor.id,
        allowed_tools=['tool_a'],
        allowed_workspace_operations=['pipeline.list'],
    )
    fake_adapter = SimpleNamespace(name='fake-adapter')
    ap = _make_recovery_app(
        clean_agent_state,
        descriptor=descriptor,
        agent_record=agent_record,
        bot=SimpleNamespace(adapter=fake_adapter),
    )
    captured: list[tuple] = []

    async def fake_run(event, binding, bound_plugins, adapter_context):
        captured.append((event, binding, bound_plugins, adapter_context))
        await RunLedgerStore(clean_agent_state).finalize_run(
            run_id=adapter_context['_recovery']['run_id'],
            status='completed',
        )
        if False:
            yield None

    ap.agent_run_orchestrator.run = fake_run

    record = await dispatch_recovery(ap, source, resume=False, reason='manual retry')
    assert record['run_id'] != source['run_id']
    assert len(ap.task_mgr.tasks) == 1
    await asyncio.wait_for(ap.task_mgr.tasks[0].task, 3)

    assert len(captured) == 1
    dispatched_event, binding, bound_plugins, adapter_context = captured[0]
    assert dispatched_event.event_id == f'recovery:{record["run_id"]}'
    assert dispatched_event.delivery.supports_streaming is True
    assert bound_plugins is None
    assert binding.binding_id == 'persisted-binding-id'
    assert binding.processor_type == processor_kind
    assert binding.processor_id == 'agent-001'
    assert binding.agent_id == 'agent-001'
    assert binding.runner_id == descriptor.id
    assert binding.resource_policy.allowed_tool_names == ['tool_a']
    assert binding.resource_policy.allowed_workspace_operations == ['pipeline.list']
    assert binding.delivery_policy.enable_streaming is expected_streaming
    assert binding.delivery_policy.enable_reply is expected_reply
    assert binding.delivery_policy.enable_interactions is expected_interactions
    assert adapter_context['_delivery_adapter'] is fake_adapter
    assert '_query' not in adapter_context
    assert '_recovery_delivery_adapter' not in adapter_context
    assert adapter_context['_recovery']['request']['mode'] == 'retry'
    assert adapter_context['_recovery']['request']['source_run_id'] == source['run_id']
    assert adapter_context['_recovery']['request']['reason'] == 'manual retry'

    ap.agent_service.get_agent.assert_awaited_once()
    ap.pipeline_service.get_pipeline.assert_not_awaited()
    ap.bot_mgr.get_bot_by_uuid.assert_awaited_once()

    store = RunLedgerStore(clean_agent_state)
    assert (await store.get_run(source['run_id']))['status'] == 'failed'
    assert (await store.get_run(record['run_id']))['status'] == 'completed'


@pytest.mark.asyncio
async def test_dispatch_recovery_standalone_agent_debug_surface_skips_bot_lookup(clean_agent_state):
    """Non-platform recovery does not require a delivery bot and passes _delivery_adapter=None."""
    from langbot.pkg.agent.runner.run_recovery import dispatch_recovery

    descriptor = make_descriptor()
    snapshot = _make_recovery_event_snapshot(surface='debug', reply_target=None)
    source = await _seed_source_run(
        clean_agent_state,
        run_id='src-debug',
        status='failed',
        runner_id=descriptor.id,
        authorization={
            'processor_type': 'agent',
            'processor_id': 'agent-001',
            'recovery_event': snapshot,
        },
    )
    ap = _make_recovery_app(
        clean_agent_state,
        descriptor=descriptor,
        agent_record=_make_standalone_agent_record(runner_id=descriptor.id),
        bot=None,
    )
    captured_contexts: list[dict] = []

    async def fake_run(event, binding, bound_plugins, adapter_context):
        captured_contexts.append(adapter_context)
        await RunLedgerStore(clean_agent_state).finalize_run(
            run_id=adapter_context['_recovery']['run_id'],
            status='completed',
        )
        if False:
            yield None

    ap.agent_run_orchestrator.run = fake_run

    record = await dispatch_recovery(ap, source, resume=False)
    await asyncio.wait_for(ap.task_mgr.tasks[0].task, 3)

    ap.bot_mgr.get_bot_by_uuid.assert_not_awaited()
    assert captured_contexts[0]['_delivery_adapter'] is None
    assert (await RunLedgerStore(clean_agent_state).get_run(record['run_id']))['status'] == 'completed'


@pytest.mark.asyncio
async def test_dispatch_recovery_rejects_missing_or_mismatched_standalone_agent_and_bot(clean_agent_state):
    """Standalone Agent recovery fails closed on missing agent, kind mismatch, runner change, or missing delivery bot."""
    from langbot.pkg.agent.runner.run_recovery import dispatch_recovery

    descriptor = make_descriptor()
    snapshot = _make_recovery_event_snapshot(
        reply_target={'target_type': 'person', 'target_id': 'u-42', 'message_id': 'm-1'},
    )
    source = await _seed_source_run(
        clean_agent_state,
        run_id='src-standalone-errors',
        status='failed',
        runner_id=descriptor.id,
        authorization={
            'processor_type': 'agent',
            'processor_id': 'agent-001',
            'recovery_event': snapshot,
        },
    )

    # 1. Agent deleted / missing.
    ap_missing = _make_recovery_app(clean_agent_state, descriptor=descriptor, agent_record=None)
    with pytest.raises(ValueError, match='Processor is no longer available'):
        await dispatch_recovery(ap_missing, source)

    # 2. Agent kind changed (stored as agent, returned as event_processor).
    ap_kind = _make_recovery_app(
        clean_agent_state,
        descriptor=descriptor,
        agent_record=_make_standalone_agent_record(kind='event_processor', runner_id=descriptor.id),
    )
    with pytest.raises(ValueError, match='Processor is no longer available'):
        await dispatch_recovery(ap_kind, source)

    # 3. Agent runner_id changed since original run.
    ap_changed_runner = _make_recovery_app(
        clean_agent_state,
        descriptor=descriptor,
        agent_record=_make_standalone_agent_record(runner_id='plugin:other/runner/default'),
    )
    with pytest.raises(ValueError, match='Processor Runner has changed'):
        await dispatch_recovery(ap_changed_runner, source)

    # 4. Agent config has empty runner.id -> _agent_product_to_binding returns None.
    ap_empty_runner = _make_recovery_app(
        clean_agent_state,
        descriptor=descriptor,
        agent_record=_make_standalone_agent_record(runner_id=''),
    )
    with pytest.raises(ValueError, match='Processor Runner has changed'):
        await dispatch_recovery(ap_empty_runner, source)

    # 5. Platform delivery bot no longer exists.
    ap_missing_bot = _make_recovery_app(
        clean_agent_state,
        descriptor=descriptor,
        agent_record=_make_standalone_agent_record(runner_id=descriptor.id),
        bot=None,
    )
    with pytest.raises(ValueError, match='original delivery bot is no longer available'):
        await dispatch_recovery(ap_missing_bot, source)


@pytest.mark.asyncio
async def test_dispatch_recovery_validation_guards(clean_agent_state):
    """dispatch_recovery enforces terminal status, resume eligibility, durable unredacted input, scope match, and processor presence."""
    from langbot.pkg.agent.runner.run_recovery import dispatch_recovery

    descriptor = make_descriptor()
    ap = _make_recovery_app(
        clean_agent_state,
        descriptor=descriptor,
        agent_record=_make_standalone_agent_record(runner_id=descriptor.id),
        bot=SimpleNamespace(adapter=Mock()),
    )

    # 1. Non-terminal source run cannot be retried/resumed.
    running_source = await _seed_source_run(clean_agent_state, run_id='src-running', status='running')
    with pytest.raises(ValueError, match='Only terminal runs'):
        await dispatch_recovery(ap, running_source)

    # 2. Completed source run cannot be resumed (retry is allowed, resume is not).
    completed_source = await _seed_source_run(clean_agent_state, run_id='src-completed', status='completed')
    with pytest.raises(ValueError, match='completed run has no interrupted work'):
        await dispatch_recovery(ap, completed_source, resume=True)

    # 3. Missing or redacted recovery_event snapshot is rejected.
    redacted_source = await _seed_source_run(
        clean_agent_state,
        run_id='src-redacted',
        status='failed',
        authorization={
            'processor_type': 'agent',
            'processor_id': 'agent-001',
            'recovery_event': _make_recovery_event_snapshot(
                input_payload={'text': 'hi', 'attachments': [{'content_redacted': True}]}
            ),
        },
    )
    with pytest.raises(ValueError, match='no complete durable input'):
        await dispatch_recovery(ap, redacted_source)

    # 4. Snapshot workspace/bot scope mismatch is rejected.
    mismatched_source = await _seed_source_run(
        clean_agent_state,
        run_id='src-scope-mismatch',
        status='failed',
        workspace_id='workspace-test',
        bot_id='bot-1',
        authorization={
            'processor_type': 'agent',
            'processor_id': 'agent-001',
            'recovery_event': _make_recovery_event_snapshot(workspace_id='workspace-other', bot_id='bot-1'),
        },
    )
    with pytest.raises(ValueError, match='does not match the recorded execution scope'):
        await dispatch_recovery(ap, mismatched_source)

    # 5. Missing processor_id is rejected.
    no_proc_source = await _seed_source_run(
        clean_agent_state,
        run_id='src-no-proc',
        status='failed',
        agent_id=None,
        authorization={
            'processor_type': 'agent',
            'recovery_event': _make_recovery_event_snapshot(),
        },
    )
    with pytest.raises(ValueError, match='no processor to dispatch'):
        await dispatch_recovery(ap, no_proc_source)

    # 6. Missing pipeline in pipeline mode is rejected.
    missing_pipe_source = await _seed_source_run(
        clean_agent_state,
        run_id='src-missing-pipe',
        status='failed',
        authorization={
            'processor_type': 'pipeline',
            'processor_id': 'pipe-gone',
            'recovery_event': _make_recovery_event_snapshot(),
        },
    )
    with pytest.raises(ValueError, match='Pipeline is no longer available'):
        await dispatch_recovery(ap, missing_pipe_source)

    # 7. Resume on a Runner that does not advertise supports_resume=True is rejected.
    no_resume_descriptor = make_descriptor()
    no_resume_descriptor.raw_manifest = {'metadata': {'supports_resume': False}}
    ap_no_resume = _make_recovery_app(
        clean_agent_state,
        descriptor=no_resume_descriptor,
        agent_record=_make_standalone_agent_record(runner_id=no_resume_descriptor.id),
        bot=SimpleNamespace(adapter=Mock()),
    )
    no_resume_source = await _seed_source_run(
        clean_agent_state,
        run_id='src-no-resume',
        status='failed',
        runner_id=no_resume_descriptor.id,
        authorization={
            'processor_type': 'agent',
            'processor_id': 'agent-001',
            'recovery_event': _make_recovery_event_snapshot(),
        },
    )
    with pytest.raises(ValueError, match='does not support checkpoint resume'):
        await dispatch_recovery(ap_no_resume, no_resume_source, resume=True)


@pytest.mark.asyncio
async def test_dispatch_recovery_finalizes_new_run_on_task_creation_and_background_errors(clean_agent_state):
    """Errors during task scheduling or background execution finalize the child recovery run cleanly."""
    from langbot.pkg.agent.runner.run_recovery import dispatch_recovery

    descriptor = make_descriptor()
    snapshot = _make_recovery_event_snapshot(surface='debug', reply_target=None)

    # Case A: task_mgr.create_user_task raises synchronously -> child run finalized as 'failed'.
    source_a = await _seed_source_run(
        clean_agent_state,
        run_id='src-task-fail',
        status='failed',
        runner_id=descriptor.id,
        authorization={
            'processor_type': 'agent',
            'processor_id': 'agent-001',
            'recovery_event': snapshot,
        },
    )
    ap_a = _make_recovery_app(
        clean_agent_state,
        descriptor=descriptor,
        agent_record=_make_standalone_agent_record(runner_id=descriptor.id),
    )

    def reject_task(coro, **kwargs):
        coro.close()
        raise RuntimeError('task queue full')

    ap_a.task_mgr = SimpleNamespace(create_user_task=Mock(side_effect=reject_task))
    with pytest.raises(RuntimeError, match='task queue full'):
        await dispatch_recovery(ap_a, source_a)

    import sqlalchemy as sa
    from langbot.pkg.entity.persistence.agent_run import AgentRun

    store = RunLedgerStore(clean_agent_state)
    async with clean_agent_state.connect() as conn:
        run_ids = (
            (await conn.execute(sa.select(AgentRun.run_id).where(AgentRun.run_id != source_a['run_id'])))
            .scalars()
            .all()
        )
    assert len(run_ids) == 1
    child_a = await store.get_run(run_ids[0])
    assert child_a['status'] == 'failed'
    assert child_a['status_reason'] == 'task queue full'

    # Case B: background execution raises RuntimeError -> child run finalized as 'failed'.
    source_b = await _seed_source_run(
        clean_agent_state,
        run_id='src-bg-fail',
        status='failed',
        runner_id=descriptor.id,
        authorization={
            'processor_type': 'agent',
            'processor_id': 'agent-001',
            'recovery_event': snapshot,
        },
    )
    ap_b = _make_recovery_app(
        clean_agent_state,
        descriptor=descriptor,
        agent_record=_make_standalone_agent_record(runner_id=descriptor.id),
    )

    async def failing_run(event, binding, bound_plugins, adapter_context):
        raise RuntimeError('runner crashed')
        yield None  # pragma: no cover

    ap_b.agent_run_orchestrator.run = failing_run
    record_b = await dispatch_recovery(ap_b, source_b)
    with pytest.raises(RuntimeError, match='runner crashed'):
        await asyncio.wait_for(ap_b.task_mgr.tasks[0].task, 3)

    final_b = await store.get_run(record_b['run_id'])
    assert final_b['status'] == 'failed'
    assert final_b['status_reason'] == 'runner crashed'

    # Case C: background execution is cancelled -> child run finalized as 'cancelled'.
    source_c = await _seed_source_run(
        clean_agent_state,
        run_id='src-bg-cancel',
        status='failed',
        runner_id=descriptor.id,
        authorization={
            'processor_type': 'agent',
            'processor_id': 'agent-001',
            'recovery_event': snapshot,
        },
    )
    ap_c = _make_recovery_app(
        clean_agent_state,
        descriptor=descriptor,
        agent_record=_make_standalone_agent_record(runner_id=descriptor.id),
    )
    started = asyncio.Event()

    async def hanging_run(event, binding, bound_plugins, adapter_context):
        started.set()
        await asyncio.Event().wait()
        yield None  # pragma: no cover

    ap_c.agent_run_orchestrator.run = hanging_run
    record_c = await dispatch_recovery(ap_c, source_c)
    await asyncio.wait_for(started.wait(), 2)
    ap_c.task_mgr.tasks[0].task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(ap_c.task_mgr.tasks[0].task, 3)

    final_c = await store.get_run(record_c['run_id'])
    assert final_c['status'] == 'cancelled'


@pytest.mark.asyncio
async def test_recovery_delivery_adapter_contract_branches():
    """_RecoveryDeliveryAdapter validates reply targets and selects reply_to_event / get_message / send_message."""
    from langbot.pkg.agent.runner.run_recovery import _RecoveryDeliveryAdapter

    # 1. Incomplete reply_target is rejected.
    event_no_target = AgentEventEnvelope.model_validate(_make_recovery_event_snapshot(reply_target={}))
    with pytest.raises(ValueError, match='no complete reply target'):
        _RecoveryDeliveryAdapter(SimpleNamespace(), event_no_target, quote_origin=False)

    # 2. quote_origin=True without message_id or restoration capability is rejected.
    event_no_msg_id = AgentEventEnvelope.model_validate(
        _make_recovery_event_snapshot(reply_target={'target_type': 'group', 'target_id': 'g-1'})
    )
    with pytest.raises(ValueError, match='cannot restore the original message'):
        _RecoveryDeliveryAdapter(SimpleNamespace(send_message=AsyncMock()), event_no_msg_id, quote_origin=True)

    event_with_msg_id = AgentEventEnvelope.model_validate(
        _make_recovery_event_snapshot(reply_target={'target_type': 'group', 'target_id': 'g-1', 'message_id': 'm-9'})
    )
    with pytest.raises(ValueError, match='cannot restore the original message'):
        _RecoveryDeliveryAdapter(SimpleNamespace(send_message=AsyncMock()), event_with_msg_id, quote_origin=True)

    # 3. Adapter without reply_to_event: quote_origin=False uses send_message; quote_origin=True uses get_message + reply_message.
    legacy_adapter = SimpleNamespace(
        send_message=AsyncMock(return_value='sent'),
        get_message=AsyncMock(return_value='orig-msg'),
        reply_message=AsyncMock(return_value='quoted'),
    )
    wrapped_plain = _RecoveryDeliveryAdapter(legacy_adapter, event_with_msg_id, quote_origin=False)
    assert await wrapped_plain.is_stream_output_supported() is False
    assert await wrapped_plain.reply_message(None, 'hello', quote_origin=False) == 'sent'
    legacy_adapter.send_message.assert_awaited_once_with('group', 'g-1', 'hello')

    wrapped_quoted = _RecoveryDeliveryAdapter(legacy_adapter, event_with_msg_id, quote_origin=True)
    assert await wrapped_quoted.reply_message(None, 'hello quoted', quote_origin=True) == 'quoted'
    legacy_adapter.get_message.assert_awaited_once_with(chat_type='group', chat_id='g-1', message_id='m-9')
    legacy_adapter.reply_message.assert_awaited_once_with('orig-msg', 'hello quoted', quote_origin=True)


@pytest.mark.asyncio
async def test_committed_checkpoint_preserves_latest_cursor_across_long_stream(clean_agent_state):
    import json

    from langbot.pkg.agent.runner.run_recovery import dispatch_recovery
    from langbot.pkg.entity.persistence.agent_run import AgentRunEvent

    descriptor = make_descriptor()
    descriptor.raw_manifest = {'metadata': {'supports_resume': True}}
    source = await _seed_source_run(
        clean_agent_state,
        runner_id=descriptor.id,
        authorization={
            'processor_type': 'agent',
            'recovery_event': _make_recovery_event_snapshot(surface='debug'),
            'recovery_checkpoint': [
                {'type': 'processor.log', 'data': {'text': 'old debug line'}},
                {'type': 'state.updated', 'data': {'key': 'session', 'scope': 'conversation', 'value': 'native'}},
            ],
        },
    )
    store = RunLedgerStore(clean_agent_state)
    call = {'tool_name': 'publish', 'tool_call_id': 'one'}
    await store.append_event(run_id=source['run_id'], sequence=1, event_type='tool.call.started', data=call)
    await store.append_event(
        run_id=source['run_id'], sequence=2, event_type='tool.call.completed', data={**call, 'result': {'id': 17}}
    )
    delta = json.dumps({'chunk': {'content': 'x' * 1100}})
    async with clean_agent_state.begin() as connection:
        await connection.execute(
            AgentRunEvent.__table__.insert(),
            [
                dict(run_id=source['run_id'], source='runner', sequence=i, type='message.delta', data_json=delta)
                for i in range(3, 1004)
            ],
        )
    await store.append_event(run_id=source['run_id'], sequence=1004, event_type='run.progress', data={'progress': 99})
    await store.append_event(run_id=source['run_id'], sequence=1005, event_type='audit', source='host')
    ap = _make_recovery_app(
        clean_agent_state, descriptor=descriptor, agent_record=_make_standalone_agent_record(runner_id=descriptor.id)
    )
    captured = []

    async def run(event, binding, plugins, adapter_context):
        captured.append(adapter_context['_recovery']['request'])
        yield None

    ap.agent_run_orchestrator.run = run
    with pytest.raises(ValueError, match='bounded context'):
        await dispatch_recovery(ap, source, resume=True)
    descriptor.raw_manifest['metadata']['resume_checkpoint'] = 'committed_events'
    with pytest.raises(ValueError, match='latest committed'):
        await dispatch_recovery(ap, source, resume=True, from_sequence=2)
    await dispatch_recovery(ap, source, resume=True, from_sequence=1004)
    await ap.task_mgr.tasks[0].task
    (request,) = captured
    assert request['from_sequence'] == 1004
    assert [item['type'] for item in request['events']] == ['state.updated', 'tool.call.started', 'tool.call.completed']
    assert request['events'][0]['data']['value'] == 'native'
    assert request['events'][2]['data']['result'] == {'id': 17}
    rows, *_ = await store.page_run_events(run_id=source['run_id'], after_sequence=1002)
    assert [item['type'] for item in rows] == ['message.delta', 'run.progress', 'audit']


@pytest.mark.asyncio
async def test_resume_follows_progress_but_admission_failure_does_not_consume_checkpoint(clean_agent_state):
    store = RunLedgerStore(clean_agent_state)
    source = await _seed_source_run(clean_agent_state)

    async def attempt(run_id, mode='resume'):
        return await store.create_recovery_run(
            source_run_id=source['run_id'],
            run_id=run_id,
            event_id=f'event-{run_id}',
            metadata={'recovery': {'mode': mode}},
        )

    await attempt('preparation')
    await store.finalize_run(run_id='preparation', status='failed', status_reason='task queue full')
    assert (await attempt('entered'))[1]
    await store.append_event(
        run_id='entered', sequence=1, event_type='tool.call.started', data={'tool_call_id': 'publish'}
    )
    await store.finalize_run(run_id='entered', status='failed')
    with pytest.raises(ValueError, match='latest attempt entered'):
        await attempt('duplicate')
    assert await store.get_run('duplicate') is None
    assert (await attempt('explicit', 'retry'))[1]
    await store.finalize_run(run_id='explicit', status='completed')
    with pytest.raises(ValueError, match='latest attempt entered'):
        await attempt('still-stale')


@pytest.mark.asyncio
@pytest.mark.parametrize('prior_mode', ['resume', 'retry'])
async def test_pre_upgrade_recovery_record_only_reuses_a_completed_resume(clean_agent_state, prior_mode):
    store = RunLedgerStore(clean_agent_state)
    source = await _seed_source_run(clean_agent_state, authorization={'recovery_run_id': 'old-attempt'})
    await store.create_run(
        run_id='old-attempt',
        event_id='prior',
        binding_id=source['binding_id'],
        runner_id=source['runner_id'],
        workspace_id=source['workspace_id'],
        metadata={'recovery': {'mode': prior_mode, 'source_run_id': source['run_id']}},
    )
    await store.finalize_run(run_id='old-attempt', status='completed')
    if prior_mode == 'resume':
        _, created = await store.create_recovery_run(
            source_run_id=source['run_id'],
            run_id='explicit',
            event_id='explicit',
            metadata={'recovery': {'mode': 'retry'}},
        )
        assert created
        await store.finalize_run(run_id='explicit', status='completed')
    child, created = await store.create_recovery_run(
        source_run_id=source['run_id'],
        run_id='first-resume',
        event_id='new',
        metadata={'recovery': {'mode': 'resume'}},
    )
    assert child['run_id'] == ('old-attempt' if prior_mode == 'resume' else 'first-resume')
    assert created is (prior_mode == 'retry')


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['resume', 'retry', 'legacy', 'disabled'])
async def test_resume_reasks_orphaned_question_before_continuing_native_session(clean_agent_state, mode):
    from langbot_plugin.api.agent_tools.steering import run_with_steering
    from langbot_plugin.api.entities.builtin.runner import RunnerContext, RunnerResult
    from langbot_plugin.api.proxies.runner import RunnerAPIProxy
    from langbot.pkg.agent.runner.interaction_store import (
        InteractionStore,
        InteractionExpiredError,
        InteractionScopeError,
    )
    from langbot.pkg.agent.runner.run_recovery import dispatch_recovery
    from tests.unit_tests.agent.test_interaction_manager import Adapter

    descriptor = make_descriptor()
    descriptor.capabilities.interactions = True
    descriptor.permissions.interactions = ['request']
    descriptor.raw_manifest = {
        'metadata': {'supports_resume': True, 'resume_checkpoint': 'committed_events', 'resume_questions': True}
    }
    if mode == 'legacy':
        del descriptor.raw_manifest['metadata']['resume_questions']
    if mode == 'disabled':
        descriptor.permissions.interactions = []
    target = {'target_type': 'person', 'target_id': 'sender'}
    snapshot = _make_recovery_event_snapshot(reply_target=target)
    snapshot.update(actor={'actor_type': 'user', 'actor_id': 'sender'}, conversation_id='person_sender', thread_id='t')
    ledger = RunLedgerStore(clean_agent_state)
    await ledger.create_run(
        run_id='source',
        event_id=snapshot['event_id'],
        runner_id=descriptor.id,
        binding_id='binding',
        agent_id='agent-001',
        workspace_id='workspace-test',
        bot_id='bot-1',
        conversation_id='person_sender',
        thread_id='t',
        authorization={'processor_type': 'agent', 'processor_id': 'agent-001', 'recovery_event': snapshot},
    )
    await ledger.append_event(
        run_id='source',
        sequence=1,
        event_type='state.updated',
        data={'key': 'native', 'scope': 'conversation', 'value': 'original-session'},
    )
    questions = InteractionStore(clean_agent_state)
    _, old_token = await questions.create_request(
        interaction_id='original',
        run_id='source',
        binding_id='binding',
        runner_id=descriptor.id,
        processor_type='agent',
        processor_id='agent-001',
        workspace_id='workspace-test',
        bot_id='bot-1',
        actor_id='sender',
        conversation_id='person_sender',
        thread_id='t',
        delivery_target=target,
        blocking=True,
        request={
            'interaction_id': 'original',
            'title': 'Trip',
            'kind': 'form',
            'fields': [{'id': 'old', 'label': 'Where?', 'type': 'textarea', 'default': 'private-default'}],
            'fallback_text': 'old fallback',
        },
    )
    await questions.cancel_orphaned_pending(set())
    source = await ledger.finalize_run(run_id='source', status='failed')
    adapter = Adapter()
    ap = _make_recovery_app(
        clean_agent_state,
        descriptor=descriptor,
        agent_record=_make_standalone_agent_record(runner_id=descriptor.id),
        bot=SimpleNamespace(adapter=adapter),
    )
    ap.agent_run_orchestrator = AgentRunOrchestrator(ap, FakeRegistry(descriptor))
    manager = ap.agent_run_orchestrator.interaction_manager
    host, binding = secured_host(ap, workspace_id='workspace-test', plugin_identity=descriptor.get_plugin_id())

    turns = []

    async def runner(plugin_author, plugin_name, runner_name, context):
        ctx = RunnerContext.model_validate(context)
        recovery = ctx.runtime.metadata['recovery']
        if mode == 'resume':
            assert recovery['interrupted_question'] == {'title': 'Trip', 'label': 'Where?'}
        else:
            assert 'interrupted_question' not in recovery
        ctx._api = RunnerAPIProxy(ctx, _RecoveryBridge(host, binding))

        async def turn(prompt, session_id):
            turns.append((prompt, session_id))
            yield RunnerResult.run_completed(ctx.run_id, finish_reason='stop')

        async for result in run_with_steering(
            ctx,
            lambda: ctx.api,
            turn,
            initial_prompt=ctx.input.text,
            initial_resume_session_id='',
            session_state_key='native',
        ):
            yield result.model_dump(mode='json')

    ap.plugin_connector.run_runner = runner
    child = await dispatch_recovery(ap, source, resume=mode != 'retry')
    task = ap.task_mgr.tasks[0].task
    if mode != 'resume':
        await asyncio.wait_for(task, 4)
        assert not adapter.sent.is_set()
        assert len(turns) == 1 and 'Where?' not in turns[0][0]
        return
    opened = asyncio.create_task(adapter.sent.wait())
    try:
        await asyncio.wait([task, opened], timeout=4, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            await task
        assert opened.done() and not turns
        assert adapter.token != old_token
        row = await questions.get_by_callback_token(adapter.token)
        assert row['interaction_id'] != 'original' and row['run_id'] == child['run_id']
        assert row['request']['fields'][0]['default'] is None
        args = dict(bot_id='bot-1', conversation_id='person_sender', actor_id='sender')
        with pytest.raises(InteractionExpiredError):
            await manager.consume_callback(callback_token=old_token, submission={'values': {'old': 'stale'}}, **args)
        answer = {'values': {'answer': 'Kyoto'}}
        with pytest.raises(InteractionScopeError):
            await manager.consume_callback(
                callback_token=adapter.token, submission=answer, **{**args, 'actor_id': 'other'}
            )
        record = await manager.consume_callback(callback_token=adapter.token, submission=answer, **args)
        assert manager.wake_waiter(record, 'sender')
        await asyncio.wait_for(task, 4)
    finally:
        opened.cancel()
        task.cancel()
        await asyncio.gather(opened, task, return_exceptions=True)
    ((prompt, session_id),) = turns
    assert session_id == 'original-session'
    assert 'Where?' in prompt and 'Kyoto' in prompt and 'private-default' not in prompt
    recovered = await ledger.get_run(child['run_id'])
    assert recovered['status'] == 'completed'
    assert 'interrupted_question' not in recovered['metadata']['recovery']
    assert (await questions.get_by_callback_token(old_token))['status'] == 'cancelled'
