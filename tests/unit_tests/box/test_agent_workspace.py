"""Conversation-owned working directories behind the ordinary Runner Box API."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.api.entities.builtin.platform.entities import ChatType, User
from langbot_plugin.api.entities.builtin.platform.events import MessageReceivedEvent
from langbot_plugin.api.entities.builtin.runner.delivery import DeliveryContext
from langbot_plugin.api.entities.builtin.runner.input import AgentInput
from langbot_plugin.box.errors import BoxValidationError

from langbot.pkg.agent.runner.host_models import AgentBinding, AgentEventEnvelope, BindingScope
from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.state_scope import build_state_context
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.agent.runner.run_context import RunContext, run_context
from langbot.pkg.box.binding import BoxContext
from langbot.pkg.box.agent_workspace import AgentWorkspaceTurn
from langbot.pkg.box.assistant import AssistantSandbox
from langbot.pkg.box.runner import RunnerBoxService, acquire_run_session
from tests.unit_tests.agent.test_orchestrator_integration import (
    FakeApplication,
    FakePluginConnector,
    FakeRegistry,
    RUNNER_ID,
    clean_agent_state,  # noqa: F401
    make_descriptor,
)
from tests.unit_tests.box.test_assistant_sandbox import box as sandbox, status  # noqa: F401


CONTEXT = ExecutionContext('instance', 'workspace-test', 1, bot_uuid='bot')
INSTALL = 'installation-1'
FEATURES = ['durable_workspace', 'durable_turn_release', 'agent_workspace_turn']


def ingress(
    context=CONTEXT,
    chat='alice',
    sender='alice',
    thread=None,
    agent='agent',
    route='route',
    runner=RUNNER_ID,
    message_thread=None,
):
    native = MessageReceivedEvent(chat_id=chat, sender=User(id=sender), thread_id=message_thread)
    event = AgentEventEnvelope(
        event_id='event',
        event_type='message.received',
        source='platform',
        workspace_id=context.workspace_uuid,
        bot_id=context.bot_uuid,
        conversation_id=f'person_{chat}',
        thread_id=thread,
        input=AgentInput(text='hello'),
        delivery=DeliveryContext(surface='platform', reply_target={'target_type': 'person', 'target_id': chat}),
    )
    binding = AgentBinding(
        binding_id=route,
        scope=BindingScope(scope_type='bot', scope_id=context.bot_uuid),
        agent_id=agent,
        processor_id=agent,
        runner_id=runner,
    )
    return event, native, binding


def prepare(box, run='run', context=CONTEXT, install=INSTALL, backend='docker', **changes):
    event, native, binding = ingress(context=context, **changes)
    query = SimpleNamespace(_run_context=RunContext(box=BoxContext(backend=backend, limits={}, e2b_config={})))
    state = build_state_context(event, binding, SimpleNamespace(id=binding.runner_id))
    owner = AgentWorkspaceTurn.capture_owner(
        context, event, native, binding, SimpleNamespace(installation_uuid=install), state
    )
    run_context(query).box.agent_turn = AgentWorkspaceTurn.for_run(box.ap, backend, run, context, owner)
    return query


@pytest.fixture
def api(sandbox):  # noqa: F811
    box = sandbox
    box.ap.instance_config = SimpleNamespace(data={'box': {'agent_workspaces': {'enabled': True}}})
    box.ap.box_service = box
    box.assistant = AssistantSandbox(box)
    status(box, features=FEATURES)
    box.client.finish_durable_turn = AsyncMock(return_value=True)
    sessions = box.client.get_sessions.return_value

    async def create(context, spec, *, selected_backend, **kwargs):
        assert spec['session_id'] == spec['durable_workspace']
        item = dict(
            session_id=spec['session_id'] + '-backend-' + selected_backend,
            session_generation=f'g{box.create_session.await_count}',
            durable_workspace=spec['durable_workspace'],
            durable_turn_tracked=True,
            backend_name=selected_backend,
        )
        sessions[:] = [row for row in sessions if row['session_id'] != item['session_id']]
        sessions.append(item)
        return item

    box.create_session.side_effect = create
    return RunnerBoxService(box)


@pytest.fixture
def reserved(monkeypatch):
    reserve = AsyncMock()
    monkeypatch.setattr('langbot.pkg.box.agent_retention.reserve_agent_directory', reserve)
    return reserve


def test_stable_owner_only_uses_host_identity(api):
    def owner(**kwargs):
        return run_context(prepare(api.box, **kwargs)).box.agent_turn.name

    name = owner()
    assert len(name) == 32 and name.startswith('agent-')
    assert name == owner(run='next', backend='nsjail', context=dataclasses.replace(CONTEXT, placement_generation=2))
    others = [
        owner(sender='bob'),
        owner(chat='other'),
        owner(thread='topic'),
        owner(agent='other'),
        owner(route='other'),
        owner(runner='other'),
        owner(install='reinstalled'),
        owner(context=dataclasses.replace(CONTEXT, instance_uuid='elsewhere')),
        owner(context=dataclasses.replace(CONTEXT, workspace_uuid='other')),
        owner(context=dataclasses.replace(CONTEXT, bot_uuid='other')),
    ]
    assert len(set([name, *others])) == 11
    api.box.create_session.assert_not_called()


def test_private_message_threads_partition_only_unscoped_conversations(api):
    def owner(**kwargs):
        return run_context(prepare(api.box, **kwargs)).box.agent_turn.name

    main = owner()
    first = owner(message_thread='topic-1')
    assert first == owner(run='next', message_thread='topic-1')
    assert len({main, first, owner(message_thread='topic-2')}) == 3
    # Do not hash the platform thread a second time for an already scoped run.
    assert owner(thread='topic-1', message_thread='topic-1') == owner(thread='topic-1')


def test_opt_in_and_native_private_message_required(api):
    box = api.box
    box.ap.instance_config.data['box'].clear()
    assert run_context(prepare(box)).box.agent_turn is None
    box.ap.instance_config.data['box']['agent_workspaces'] = {'enabled': True}
    assert run_context(prepare(box, backend='e2b')).box.agent_turn is None
    assert run_context(prepare(box, install=None)).box.agent_turn is None
    event, native, binding = ingress()
    state = build_state_context(event, binding, make_descriptor())
    installation = SimpleNamespace(installation_uuid=INSTALL)

    def turn():
        owner = AgentWorkspaceTurn.capture_owner(CONTEXT, event, native, binding, installation, state)
        return AgentWorkspaceTurn.for_run(box.ap, 'docker', 'run', CONTEXT, owner)

    assert turn() is not None
    native.chat_type = ChatType.GROUP
    assert turn() is None
    native.chat_type = ChatType.PRIVATE
    event.source = 'webui'
    assert turn() is None
    event.source = 'platform'
    binding.processor_type = 'pipeline'
    assert turn() is None
    binding.processor_type = 'agent'
    native = None
    assert turn() is None


async def test_runner_cannot_select_or_bind_another_owner_or_generation(api, reserved):
    first, second = prepare(api.box), prepare(api.box, chat='other')
    assert await api.sessions(CONTEXT, first, installation_uuid=INSTALL) == []
    a, b = [
        (await api.acquire(CONTEXT, {'reuse_key': 'global'}, q, installation_uuid=INSTALL))['id']
        for q in (first, second)
    ]
    assert a != b
    assert [s['session_id'] for s in await api.sessions(CONTEXT, first, installation_uuid=INSTALL)] == [a]
    assert await api.sessions(CONTEXT) == []
    for query, run, box_id, installation in (
        (first, 'run', b, INSTALL),
        (first, 'other', a, INSTALL),
        (first, 'run', a, 'other'),
        (SimpleNamespace(), 'run', a, INSTALL),
    ):
        with pytest.raises(BoxValidationError):
            await api.bind(CONTEXT, query, run, box_id, installation_uuid=installation)
    with pytest.raises(BoxValidationError):
        await api.acquire(CONTEXT, {'reuse_key': 'other'}, first, installation_uuid='other')
    with pytest.raises(BoxValidationError):
        await api.acquire(
            dataclasses.replace(CONTEXT, placement_generation=2), {'reuse_key': 'key'}, first, installation_uuid=INSTALL
        )
    await api.bind(CONTEXT, first, 'run', a, installation_uuid=INSTALL)
    turn = run_context(first).box.agent_turn
    assert run_context(first).box.binding.spec['durable_workspace'] == turn.name
    assert run_context(first).box.binding.spec['workspace_quota_mb'] == 2048
    assert run_context(first).box.binding.spec['durable_turn_id'] == turn.id
    api.box.client.get_sessions.return_value[-1]['session_generation'] = 'replacement'
    with pytest.raises(BoxValidationError, match='replaced'):
        await api.bind(CONTEXT, second, 'run', b, installation_uuid=INSTALL)
    # Command timeout recovery runs through the same acquire helper as BoxService.
    result = await acquire_run_session(
        api.box, CONTEXT, first, dict(run_context(first).box.binding.spec, session_id=a), 'docker'
    )
    assert result['session_id'] == a and result['session_generation'] == 'g3'
    assert reserved.await_count == 2
    await turn.finish(api.box.client)
    api.box.client.finish_durable_turn.assert_awaited_once_with(a, 'g3', turn.id, CONTEXT)


@pytest.mark.parametrize(
    ('provider', 'features'),
    [
        ('local', FEATURES[:-1]),
        ('local', [*FEATURES, 'juicefs_workspace']),
        ('local', [*FEATURES, 'opensandbox_workspace']),
        ('juicefs', [*FEATURES, 'juicefs_workspace', 'juicefs_auto_mount', 'opensandbox_workspace']),
        ('juicefs', [*FEATURES, 'juicefs_workspace']),
    ],
)
async def test_no_fallback_to_a_different_storage_or_legacy_runtime(api, reserved, provider, features):
    api.box.ap.instance_config.data['box']['workspace_storage'] = {'provider': provider}
    status(api.box, features=features)
    query = prepare(api.box)
    with pytest.raises(BoxValidationError, match='matching Box Runtime'):
        await api.acquire(CONTEXT, {'reuse_key': 'k'}, query, installation_uuid=INSTALL)
    reserved.assert_not_called()
    api.box.create_session.assert_not_called()


async def test_cancel_in_flight_acquire_releases_juicefs_claim(api, reserved):
    box = api.box
    box.ap.instance_config.data['box']['workspace_storage'] = {'provider': 'juicefs'}
    status(box, features=[*FEATURES, 'juicefs_workspace', 'juicefs_auto_mount'])
    query = prepare(box, backend='nsjail')
    turn = run_context(query).box.agent_turn
    started, proceed = asyncio.Event(), asyncio.Event()
    create = box.create_session.side_effect

    async def delayed(*args, **kwargs):
        started.set()
        await proceed.wait()
        return await create(*args, **kwargs)

    box.create_session.side_effect = delayed
    task = asyncio.create_task(api.acquire(CONTEXT, {'reuse_key': 'k'}, query, installation_uuid=INSTALL))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    finish = asyncio.create_task(turn.finish(box.client))
    await asyncio.sleep(0)
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await finish
    reserved.assert_awaited_once_with(box, CONTEXT, turn.name, 'nsjail')
    box.client.finish_durable_turn.assert_awaited_once_with(turn.name + '-backend-nsjail', 'g1', turn.id, CONTEXT)


@pytest.mark.parametrize('cancel', [True, False])
async def test_orchestrator_releases_after_transient_file_cleanup(api, reserved, clean_agent_state, cancel):  # noqa: F811
    from langbot.pkg.agent.runner.session_registry import get_session_registry

    started = asyncio.Event()
    calls = []
    captured = []
    box = api.box

    class Runner(FakePluginConnector):
        async def run_runner(self, **kwargs):
            run_id = kwargs['context']['run_id']
            stored = await get_session_registry().get(run_id)
            query = stored['execution_query']
            assert run_context(query).box is None
            # A late mutation of the transport event cannot retarget a private workspace.
            native.sender.id = 'another-member'
            info = await api.acquire(CONTEXT, {'reuse_key': 'user-supplied'}, query, installation_uuid=INSTALL)
            await api.bind(CONTEXT, query, run_id, info['id'], installation_uuid=INSTALL)
            assert run_context(query).box.agent_turn.name == expected_owner
            captured.append(query)
            started.set()
            if cancel:
                await asyncio.Event().wait()
            yield {'type': 'run.completed', 'data': {'finish_reason': 'stop'}}

    app = FakeApplication(Runner(), clean_agent_state)
    app.box_service = box
    app.instance_config = box.ap.instance_config
    app.artifact_service = SimpleNamespace(expire_run_outputs=AsyncMock(return_value=0))
    box.cleanup_run_files = AsyncMock(side_effect=lambda _: calls.append('files'))
    box.client.finish_durable_turn.side_effect = lambda *_: calls.append('turn')
    runner = AgentRunOrchestrator(app, FakeRegistry(make_descriptor()))
    installation = SimpleNamespace(installation_uuid=INSTALL)
    app.plugin_connector.runner_installations = AsyncMock(return_value=(installation, (installation,)))
    runner.resource_builder.apply_installation_grants = Mock(return_value=True)
    event, native, binding = ingress()
    binding.delivery_policy.enable_reply = False
    binding.runner_config = {'model': 'model-1'}
    expected_owner = AgentWorkspaceTurn.capture_owner(
        CONTEXT, event, native, binding, installation, build_state_context(event, binding, make_descriptor())
    ).name

    async def consume():
        async for _ in runner.run(
            event, binding, adapter_context={'_platform_event': native, '_execution_context': CONTEXT}
        ):
            pass

    task = asyncio.create_task(consume())
    if cancel:
        try:
            await asyncio.wait_for(started.wait(), 3)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    else:
        await task
    assert calls == ['files', 'turn']
    assert run_context(captured[0]).box is None


async def test_queued_acquire_uses_the_confirmed_durable_generation(api, reserved):
    query = prepare(api.box)
    started, proceed = asyncio.Event(), asyncio.Event()
    create = api.box.create_session.side_effect
    receipt = None

    async def delayed(context, spec, **kwargs):
        nonlocal receipt
        if receipt is None:
            started.set()
            await proceed.wait()
            receipt = await create(context, spec, **kwargs)
        else:
            assert spec.get('expected_session_generation') == receipt['session_generation']
        return receipt

    api.box.create_session.side_effect = delayed

    async def acquire():
        return await api.acquire(CONTEXT, {'reuse_key': 'k'}, query, installation_uuid=INSTALL)

    first = asyncio.create_task(acquire())
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(acquire())
    await asyncio.sleep(0)
    proceed.set()
    assert await first == await second
    await run_context(query).box.agent_turn.finish(api.box.client)
    api.box.client.finish_durable_turn.assert_awaited_once()
