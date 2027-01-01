"""The management assistant releases its own E2B session at the approval boundary."""

import asyncio
import datetime as dt
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot_plugin.box import e2b_backend
from langbot_plugin.box.models import (
    BoxExecutionResult,
    BoxExecutionStatus,
    SandboxAdmissionGrant,
    SandboxAdmissionPolicy,
)
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.tenancy import namespace_session_id

from langbot.pkg.agent.runner.run_context import RunContext, run_context
from langbot.pkg.box.binding import BoxContext
from langbot.pkg.box.assistant import AssistantSandbox
from langbot.pkg.box.managed_turn import ManagedBoxTurn
from langbot.pkg.box.policy import WorkspaceSandboxSelection
from langbot.pkg.box.runner import RunnerBoxService
from langbot.pkg.box.schedule_executor import BoxScriptScheduledExecutor
from langbot.pkg.box.service import BoxService
from tests.unit_tests.api.test_assistant_batches import calls, create
from tests.unit_tests.api.test_management_assistant import assistant, context  # noqa: F401
from tests.unit_tests.box.test_assistant_sandbox import SESSION, box, status  # noqa: F401
from tests.unit_tests.box.test_box_rpc_error_compatibility import context as scheduled_context
from tests.utils.box import BOX_ACTION_CONTEXT, BOX_CONTEXT, InProcessBoxRuntimeClient, make_app


async def test_e2b_assistant_approval_and_resume_release_each_generation(assistant, box):  # noqa: F811
    service, ap, provider = assistant
    ap.box_service = box
    box.assistant = AssistantSandbox(box)
    selected = {'revision': 'rev', 'config': {'template': 'qa'}}
    box.resolve_workspace_selection.return_value = {'backend': 'e2b', 'e2b': selected, 'limits': {}}
    status(box, backend={'name': 'e2b', 'available': True}, features=['durable_workspace', 'durable_turn_release'])
    info = {**SESSION, 'session_id': 'assistant-backend-e2b-rev', 'backend_name': 'e2b', 'durable_turn_tracked': True}
    first, second = [{**info, 'session_generation': generation} for generation in ('g1', 'g2')]
    box.create_session.side_effect = [first, second]
    box.client.get_sessions.side_effect = [[first], [second]]
    box.client.finish_durable_turn = AsyncMock(return_value=True)
    provider.invoke_llm.side_effect = [
        calls(('read', {'path': 'summary.txt'})),
        calls(create('Daily')),
        calls(('read', {'path': 'summary.txt'})),
        Message(role='assistant', content='Done'),
    ]
    request = context()
    created = await service.create(request)
    waiting = await service.turn(request, created['uuid'], 0, 'Check the summary and propose a pipeline')
    assert waiting['status'] == 'approval'
    box.client.finish_durable_turn.assert_awaited_once()
    resumed = await service.turn(request, created['uuid'], waiting['revision'], approved=True)
    assert resumed['status'] == 'ready'
    receipts = box.client.finish_durable_turn.await_args_list
    opens = box.create_session.await_args_list
    assert len(opens) == len(receipts) == 2
    turn_ids = []
    for call, release, session in zip(opens, receipts, [first, second], strict=True):
        assert call.kwargs['selected_backend'] == 'e2b' and call.kwargs['selected_e2b_config'] == selected
        turn_id = call.args[1]['durable_turn_id']
        assert release.args[:3] == (session['session_id'], session['session_generation'], turn_id)
        turn_ids.append(turn_id)
    assert turn_ids[0] != turn_ids[1]


async def test_managed_global_binding_never_claims_the_assistant_workspace(box):  # noqa: F811
    box.managed_admission_required = True
    box.client.finish_durable_turn = AsyncMock()
    session = {'session_id': 'global', 'session_generation': 'g1', 'backend_name': 'e2b', 'status': 'idle'}
    box.create_session.return_value = session
    box.client.get_sessions.return_value = [session]
    api = RunnerBoxService(box)
    request = context()
    query = SimpleNamespace()
    async with AssistantSandbox(box).turn():
        assert (await api.acquire(request, {'reuse_key': 'global'}, query))['id'] == 'global'
        await api.bind(request, query, 'active-run', 'global')
    acquired = box.create_session.await_args.args[1]
    assert acquired['session_id'] == 'global'
    assert 'durable_workspace' not in acquired and 'durable_turn_id' not in acquired
    assert (
        run_context(query).box.binding.session_id == 'global'
        and run_context(query).box.binding.session_generation == 'g1'
    )
    box.client.finish_durable_turn.assert_not_awaited()


@pytest.mark.parametrize('failure', [RuntimeError, asyncio.CancelledError])
async def test_release_timeout_preserves_original_turn_outcome(box, failure):  # noqa: F811
    sandbox = AssistantSandbox(box)
    status(box, features=['durable_workspace', 'durable_turn_release'])
    box.create_session.return_value = {**SESSION, 'durable_turn_tracked': True}
    box.client.finish_durable_turn = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(failure, match='interrupted'):
        async with sandbox.turn():
            await sandbox.call(context(), 'read', {'path': 'summary.txt'})
            raise failure('interrupted')
    box.client.finish_durable_turn.assert_awaited_once()


@pytest.mark.parametrize('with_runner', [False, True], ids=['standalone', 'shared-global'])
async def test_scheduled_script_preserves_managed_idle_pause(monkeypatch, tmp_path, with_runner):
    logger = Mock()
    app = make_app(logger)
    app.deployment = SimpleNamespace(multi_workspace_enabled=True)
    config = app.instance_config.data['box']
    config.update(
        backend='opensandbox',
        opensandbox={'allow_writable_rootfs': True},
        runtime={'endpoint': 'ws://box:5410'},
        admission=SandboxAdmissionPolicy(
            required=True,
            required_backend='opensandbox',
            workspace_backends=['e2b'],
            read_only_rootfs=False,
            workspace_quota_mb=32,
        ).model_dump(),
    )
    backend = e2b_backend.E2BSandboxBackend
    monkeypatch.setattr(backend, 'check_workspace_quota', AsyncMock())
    monkeypatch.setattr(backend, 'pause_managed_session', AsyncMock())
    execute = AsyncMock(
        return_value=BoxExecutionResult(
            session_id='global', backend_name='e2b', status=BoxExecutionStatus.COMPLETED, exit_code=0, duration_ms=1
        )
    )
    monkeypatch.setattr(backend, 'exec', execute)
    runtime = BoxRuntime(logger, backends=[backend(logger)], data_dir=tmp_path / 'box')
    runtime.init(config)
    monkeypatch.setattr(runtime._managed_recovery, '_owned_ids', AsyncMock(return_value=set()))
    monkeypatch.setattr(runtime, 'get_readiness', AsyncMock(return_value={'ready': True, 'mode': 'grant_enforced'}))
    client = InProcessBoxRuntimeClient(logger, runtime, namespace_sessions=True)

    async def finish(sid, generation, token, ctx):
        return await runtime.finish_managed_turn(namespace_session_id(ctx, sid), generation, token, ctx)

    client.finish_managed_turn = finish
    client.retain_managed_turn = runtime.retain_managed_turn
    service = BoxService(app, client=client)
    service._available = True
    service._execution_selection = AsyncMock(
        return_value=WorkspaceSandboxSelection(
            'e2b', 'workspace', None, {'api_key': 'test-key', 'template': 'base'}, {}
        )
    )
    service._require_validated_workspace_sandbox = AsyncMock()
    await runtime.initialize()
    monkeypatch.setattr(e2b_backend, '_check_e2b_available', lambda: True)
    remote = SimpleNamespace(create=AsyncMock(return_value=SimpleNamespace(sandbox_id='vm')), kill=AsyncMock())
    monkeypatch.setattr(e2b_backend, '_AsyncSandbox', remote)
    try:
        await runtime.upsert_sandbox_admission_grant(
            SandboxAdmissionGrant(
                instance_uuid=BOX_CONTEXT.instance_uuid,
                workspace_uuid=BOX_CONTEXT.workspace_uuid,
                execution_generation=BOX_CONTEXT.placement_generation,
                entitlement_revision=1,
                expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=180),
                max_sessions=1,
                max_managed_processes=0,
            )
        )
        sid = namespace_session_id(BOX_ACTION_CONTEXT, 'global')
        if with_runner:
            turn = ManagedBoxTurn('runner', BOX_ACTION_CONTEXT)
            query = SimpleNamespace(
                variables={}, _run_context=RunContext(box=BoxContext(managed_turn=turn, backend='e2b'))
            )
            await RunnerBoxService(service).acquire(BOX_CONTEXT, {'reuse_key': 'global'}, query)
            assert runtime._sessions[sid].managed_turns == {turn.id}

        executor = BoxScriptScheduledExecutor(app, box_service=service, delivery_service=AsyncMock())
        result = await executor.execute(replace(scheduled_context(), workspace_uuid=BOX_CONTEXT.workspace_uuid))
        assert result.status == 'completed', result.error_message
        session = runtime._sessions[sid]
        assert execute.await_args.args[1].expected_session_generation == session.info.session_generation
        if with_runner:
            assert session.managed_turns == {turn.id} and session.pause_timer is None
            await turn.finish(client)
        assert session.managed_turns == set()
        # Drive the scheduled idle transition without waiting for wall-clock time.
        assert session.pause_timer is not None
        session.pause_timer.cancel()
        session.pause_timer = None
        assert runtime._can_pause_managed(session)
        await runtime._pause_managed_session(session)
        backend.pause_managed_session.assert_awaited_once_with(session.info)
        assert session.pause_state == 'paused'
    finally:
        await runtime.shutdown()
