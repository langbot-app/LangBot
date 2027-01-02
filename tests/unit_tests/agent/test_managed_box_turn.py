"""Managed E2B: exercise the real Runner entry point and its host-side Box lifecycle."""

import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from langbot_plugin.box.errors import BoxValidationError

from langbot.pkg.agent.runner.errors import RunnerExecutionError
from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.session_registry import get_session_registry
from langbot.pkg.agent.runner.run_context import RunContext, run_context
from langbot.pkg.box.binding import BoxContext, BoxRunGuard
from langbot.pkg.box.transfers import BoxTransferCoordinator
from tests.utils.box import bind_run, make_binding
from langbot.pkg.box.managed_turn import ManagedBoxTurn
from langbot.pkg.box.runner import RunnerBoxService
from langbot.pkg.i18n import language_scope
from tests.unit_tests.agent.test_interaction_manager import Adapter, _callback, _request, _session
from tests.unit_tests.agent.test_orchestrator_integration import (
    FakeApplication,
    FakePluginConnector,
    FakeRegistry,
    clean_agent_state,  # noqa: F401
    make_descriptor,
    make_query,
)


async def test_ended_and_wrong_run_errors_use_workspace_language():
    turn = ManagedBoxTurn('run', None)
    with language_scope('zh_Hans'):
        with pytest.raises(BoxValidationError, match='本轮沙箱操作已结束。'):
            await turn.bind(None, 'other', 'global', 'g1')
        await turn.finish(None)
        with pytest.raises(BoxValidationError, match='本轮沙箱操作已结束。'):
            await turn.acquire(None, AsyncMock())


class ManagedRuntime:
    def __init__(self, *, tracked=True):
        self.tracked = tracked
        self.calls = []
        self.holders = set()
        self.released = asyncio.Event()
        self.item = {'session_id': 'global', 'session_generation': 'g1', 'backend_name': 'e2b'}
        if tracked:
            self.item['managed_turn_supported'] = True

    async def acquire(self, context, spec, **kwargs):
        turn = spec.get('managed_turn_id')
        self.calls.append(('acquire', turn))
        if self.tracked and turn:
            self.holders.add(turn)
            return {**self.item, 'managed_turn_tracked': True}
        return dict(self.item)

    async def get_session(self, session_id, *, action_context):
        return dict(self.item) if self.item['session_id'] == session_id else None

    async def get_sessions(self, action_context):
        return [dict(self.item)]

    async def retain_managed_turn(self, session, generation, turn, action_context):
        assert session == 'global' and generation == 'g1'
        self.calls.append(('retain', turn))
        self.holders.add(turn)
        return True

    async def finish_managed_turn(self, session, generation, turn, action_context):
        assert session == 'global' and generation == 'g1'
        self.calls.append(('finish', turn))
        self.holders.remove(turn)
        self.released.set()
        return not self.holders

    async def clean_files(self, query):
        assert run_context(query).closing and run_context(query).outputs.closed
        self.calls.append(('clean', run_context(query).box.binding.run_id))


def application_with_box(connector, db, runtime):
    app = FakeApplication(connector, db)
    app.artifact_service = SimpleNamespace(expire_run_outputs=AsyncMock())
    app.box_service = SimpleNamespace(
        ap=app,
        client=runtime,
        enabled=True,
        managed_admission_required=True,
        allows_workspace_e2b=True,
        action_context=lambda ctx: ctx,
        resolve_workspace_selection=AsyncMock(return_value={'backend': 'e2b', 'e2b': {}}),
        require_workspace_sandbox=AsyncMock(side_effect=lambda ctx: ctx),
        cleanup_run_files=runtime.clean_files,
        create_session=runtime.acquire,
    )
    return app


@pytest.mark.parametrize('mode', ['done', 'error', 'cancel', 'acquire_only', 'existing', 'legacy', 'text'])
async def test_managed_hold_follows_the_actual_runner_and_terminal_cleanup(clean_agent_state, mode):  # noqa: F811
    runtime = ManagedRuntime(tracked=mode != 'legacy')
    query = make_query()

    class Connector(FakePluginConnector):
        async def run_runner(self, **kwargs):
            run = kwargs['context']['run_id']
            session = await get_session_registry().get(run)
            assert session['execution_query'] is query
            invocation = run_context(query)
            assert invocation.box is None
            service = RunnerBoxService(app.box_service)
            if mode not in ('existing', 'text'):
                await service.acquire(query._execution_context, {'reuse_key': 'global'}, query)
            if mode not in ('text', 'acquire_only'):
                for _ in range(2):
                    await service.bind(query._execution_context, query, run, 'global')
            if mode == 'text':
                assert invocation.box is None
            else:
                assert invocation.box is not None
                assert invocation.box.managed_turn.run_id == run
            if mode == 'error':
                raise RuntimeError('failed during tool call')
            if mode == 'cancel':
                raise asyncio.CancelledError
            yield {'type': 'run.completed', 'data': {'finish_reason': 'stop'}}

    app = application_with_box(Connector(), clean_agent_state, runtime)
    orchestrator = AgentRunOrchestrator(app, FakeRegistry(make_descriptor()))

    async def consume():
        return [frame async for frame in orchestrator.run_from_query(query)]

    if mode == 'error':
        with pytest.raises(RunnerExecutionError, match='failed during tool call'):
            await consume()
    elif mode == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            await consume()
    else:
        await consume()
    if mode != 'text':
        app.box_service.resolve_workspace_selection.assert_awaited_once()
    assert run_context(query).box is None and not runtime.holders
    actions = [name for name, _ in runtime.calls]
    if mode == 'text':
        app.box_service.resolve_workspace_selection.assert_not_awaited()
        assert not actions
    elif mode == 'legacy':
        assert actions == ['acquire', 'clean']
    else:
        first = 'retain' if mode == 'existing' else 'acquire'
        assert actions == ([first, 'finish'] if mode == 'acquire_only' else [first, 'clean', 'finish'])
        assert UUID(runtime.calls[0][1]).hex == runtime.calls[-1][1]


async def test_interaction_wait_releases_only_its_run_and_registers_a_new_turn(clean_agent_state):  # noqa: F811
    runtime = ManagedRuntime()
    query = make_query()
    adapter = Adapter()

    class Connector(FakePluginConnector):
        async def run_runner(self, **kwargs):
            run_id = kwargs['context']['run_id']
            service = RunnerBoxService(app.box_service)
            await service.acquire(query._execution_context, {'reuse_key': 'global'}, query)
            await service.bind(query._execution_context, query, run_id, 'global')
            session = dict(_session(), run_id=run_id, execution_query=query)
            reply = await manager.request_interaction(
                session=session,
                adapter=adapter,
                request_payload=_request(),
                timeout=5,
                on_unsupported='error',
                responders='actor',
            )
            assert reply['status'] == 'submitted'
            assert len(runtime.holders) == 2
            yield {'type': 'run.completed', 'data': {'finish_reason': 'stop'}}

    app = application_with_box(Connector(), clean_agent_state, runtime)
    orchestrator = AgentRunOrchestrator(app, FakeRegistry(make_descriptor()))
    manager = orchestrator.interaction_manager
    runtime.holders.add('another-run')

    async def consume():
        return [event async for event in orchestrator.run_from_query(query)]

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(runtime.released.wait(), timeout=4)
        assert runtime.holders == {'another-run'} and adapter.sent.is_set()
        record = await manager.consume_callback(**_callback(adapter.token))
        assert manager.wake_waiter(record, 'user-1')
        await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert [name for name, _ in runtime.calls] == ['acquire', 'finish', 'retain', 'clean', 'finish']
    assert runtime.calls[0][1] == runtime.calls[1][1]
    assert runtime.calls[2][1] == runtime.calls[4][1] != runtime.calls[0][1]
    assert runtime.holders == {'another-run'}


@pytest.mark.parametrize('mode', ['without_query', 'outside_run', 'old_client'])
async def test_unmanaged_caller_never_registers_a_holder(mode):
    runtime = ManagedRuntime()
    box = SimpleNamespace(
        client=runtime,
        managed_admission_required=True,
        allows_workspace_e2b=True,
        create_session=runtime.acquire,
        action_context=lambda ctx: ctx,
    )
    query = None if mode == 'without_query' else SimpleNamespace(_run_context=RunContext(box=BoxContext(backend='e2b')))
    if mode == 'old_client':
        box.client = SimpleNamespace()
        assert ManagedBoxTurn.for_run(box, query, 'run-id', 'ctx') is None
    await RunnerBoxService(box).acquire('ctx', {'reuse_key': 'global'}, query)
    assert runtime.calls == [('acquire', None)]
    assert not runtime.holders


@pytest.mark.parametrize('backend, required', [('e2b', False), ('e2b', None), ('docker', True)])
def test_turn_requires_both_e2b_and_explicit_managed_admission(backend, required):
    box = SimpleNamespace(client=ManagedRuntime(), action_context=lambda ctx: ctx)
    if required is not None:
        box.managed_admission_required = required
    assert (
        ManagedBoxTurn.for_run(
            box, SimpleNamespace(_run_context=RunContext(box=BoxContext(backend=backend))), 'run', 'ctx'
        )
        is None
    )


async def test_wrong_run_and_finished_turn_cannot_take_holds():
    runtime = ManagedRuntime()
    turn = ManagedBoxTurn('run', 'ctx')
    with pytest.raises(BoxValidationError):
        await turn.bind(runtime, 'other', 'global', 'g1')
    assert not turn.receipts
    await turn.finish(runtime)
    assert turn.closed
    async with turn.waiting(runtime):
        assert turn._waiting_depth == 0
    with pytest.raises(BoxValidationError):
        await turn.bind(runtime, 'run', 'global', 'g1')
    create = AsyncMock()
    with pytest.raises(BoxValidationError):
        await turn.acquire(runtime, create)
    create.assert_not_awaited()
    assert not turn.receipts and not runtime.calls


async def test_generation_replacement_only_retires_the_replaced_session():
    runtime = SimpleNamespace(retain_managed_turn=AsyncMock(return_value=True), finish_managed_turn=AsyncMock())
    turn = ManagedBoxTurn('run', 'ctx')
    await turn.bind(runtime, 'run', 'first', 'g1')
    await turn.bind(runtime, 'run', 'second', 'g1')
    await turn.bind(runtime, 'run', 'first', 'g2')
    await turn.finish(runtime)
    assert {call.args for call in runtime.finish_managed_turn.await_args_list} == {
        ('first', 'g2', turn.id, 'ctx'),
        ('second', 'g1', turn.id, 'ctx'),
    }


async def test_cancelled_wait_entry_restores_depth_and_releases_both_holds():
    runtime = ManagedRuntime()
    turn = ManagedBoxTurn('run', 'ctx')
    await turn.bind(runtime, 'run', 'global', 'g1')
    original = turn.id
    started = asyncio.Event()
    release = runtime.finish_managed_turn

    async def blocked_release(*args):
        started.set()
        await asyncio.Future()

    async def wait():
        async with turn.waiting(runtime):
            pytest.fail('Wait entry should have been cancelled')

    runtime.finish_managed_turn = blocked_release
    task = asyncio.create_task(wait())
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert turn._waiting_depth == 0
    runtime.finish_managed_turn = release
    await turn.acquire(runtime, lambda token: runtime.acquire('ctx', {'managed_turn_id': token}))
    assert turn.id != original and runtime.holders == {original, turn.id}
    assert ('global', 'g1', turn.id) in turn.receipts
    await turn.finish(runtime)
    assert runtime.holders == set()


async def test_failed_wait_release_is_retried_alongside_resumed_hold_for_same_generation():
    runtime = ManagedRuntime()
    turn = ManagedBoxTurn('run', 'ctx')
    await turn.bind(runtime, 'run', 'global', 'g1')
    original = turn.id
    release = runtime.finish_managed_turn
    runtime.finish_managed_turn = AsyncMock(side_effect=TimeoutError)
    async with turn.waiting(runtime):
        runtime.finish_managed_turn = release
    assert runtime.holders == {original, turn.id}
    await turn.finish(runtime)
    assert not runtime.holders


async def test_wait_return_does_not_replace_a_session_or_renew_an_expired_grant():
    runtime = ManagedRuntime()
    turn = ManagedBoxTurn('run', 'context')
    await turn.bind(runtime, 'run', 'global', 'g1')
    async with turn.waiting(runtime):
        assert not runtime.holders
        runtime.retain_managed_turn = AsyncMock(return_value=False)
    await turn.finish(runtime)
    runtime.retain_managed_turn.assert_awaited_once_with('global', 'g1', turn.id, 'context')
    assert [kind for kind, _ in runtime.calls] == ['retain', 'finish']


async def test_finalization_serializes_with_a_bind_in_flight():
    runtime = ManagedRuntime()
    started = asyncio.Event()
    proceed = asyncio.Event()

    async def retain(session_id, generation, token, context):
        started.set()
        await proceed.wait()
        runtime.holders.add(token)
        return True

    runtime.retain_managed_turn = retain
    turn = ManagedBoxTurn('run', 'ctx')
    bind = asyncio.create_task(turn.bind(runtime, 'run', 'global', 'g1'))
    await asyncio.wait_for(started.wait(), timeout=2)
    closing = asyncio.create_task(turn.finish(runtime))
    await asyncio.sleep(0)
    assert not closing.done()
    proceed.set()
    await asyncio.wait_for(asyncio.gather(bind, closing), timeout=2)
    assert not runtime.holders and runtime.calls == [('finish', turn.id)]


async def test_command_timeout_reacquires_for_the_same_run_and_only_releases_the_replacement():
    from langbot.pkg.box.service import BoxService

    turn = ManagedBoxTurn('run', 'ctx')
    turn.track('global', 'g1')
    binding = make_binding(
        'run',
        'global',
        {'backend': 'e2b'},
        'run',
        session_generation='g1',
        timed_out_reset=True,
        timeout_recovery_supported=True,
    )
    query = SimpleNamespace(_run_context=bind_run(RunContext(box=BoxContext(managed_turn=turn)), binding))
    acquired = {'session_id': 'global', 'session_generation': 'g2', 'managed_turn_tracked': True}
    box = SimpleNamespace(
        _query_execution_context=lambda q: 'ctx',
        _validated_execution_context=AsyncMock(return_value='ctx'),
        create_session=AsyncMock(return_value=acquired),
    )
    await BoxService._recover_timed_out_binding(box, query, binding)
    assert binding.session_generation == 'g2' and not binding.timed_out_reset
    assert box.create_session.await_args.args[1]['managed_turn_id'] == turn.id
    assert box.create_session.await_args.args[1]['recover_from_generation'] == 'g1'
    client = SimpleNamespace(finish_managed_turn=AsyncMock(return_value=True))
    await turn.finish(client)
    client.finish_managed_turn.assert_awaited_once_with('global', 'g2', turn.id, 'ctx')


async def test_concurrent_runs_keep_independent_holds_when_one_finishes():
    runtime = ManagedRuntime()
    box = SimpleNamespace(
        managed_admission_required=True,
        allows_workspace_e2b=True,
        client=runtime,
        action_context=lambda c: c,
        require_workspace_sandbox=AsyncMock(return_value='ctx'),
        create_session=runtime.acquire,
    )
    api = RunnerBoxService(box)
    turns = [ManagedBoxTurn(run, 'ctx') for run in ('first', 'second')]

    async def open_session(turn):
        q = SimpleNamespace(
            _run_context=RunContext(run_id=turn.run_id, box=BoxContext(backend='e2b', managed_turn=turn))
        )
        await api.acquire('ctx', {'reuse_key': 'global'}, q)
        await api.bind('ctx', q, turn.run_id, 'global')

    await asyncio.gather(*(open_session(turn) for turn in turns))
    first, second = turns
    assert first.id != second.id and runtime.holders == {first.id, second.id}
    await first.finish(runtime)
    assert runtime.holders == {second.id}
    await second.finish(runtime)
    assert not runtime.holders


@pytest.mark.parametrize('during_wait', [True, False], ids=['during-wait', 'after-wait'])
async def test_first_acquire_completes_across_interaction_wait(during_wait):
    runtime = ManagedRuntime()
    turn = ManagedBoxTurn('run', 'ctx')
    original = turn.id
    started = asyncio.Event()
    proceed = asyncio.Event()

    async def create(token):
        started.set()
        await proceed.wait()
        return await runtime.acquire('ctx', {'managed_turn_id': token})

    task = asyncio.create_task(turn.acquire(runtime, create))
    await started.wait()
    async with turn.waiting(runtime):
        if during_wait:
            proceed.set()
            await task
            assert not runtime.holders
    if not during_wait:
        proceed.set()
        await task
        assert runtime.calls[-2:] == [('retain', turn.id), ('finish', original)]

    assert turn.id != original
    assert runtime.holders == {turn.id}
    await turn.finish(runtime)
    assert not runtime.holders


async def test_first_acquire_completes_between_overlapping_wait_exits():
    runtime = ManagedRuntime()
    turn = ManagedBoxTurn('run', 'ctx')
    original = turn.id
    registered = asyncio.Event()
    reply = asyncio.Event()

    async def create(token):
        result = await runtime.acquire('ctx', {'managed_turn_id': token})
        registered.set()
        await reply.wait()
        return result

    task = asyncio.create_task(turn.acquire(runtime, create))
    await registered.wait()
    async with turn.waiting(runtime):
        async with turn.waiting(runtime):
            assert runtime.holders == {original}
        reply.set()
        await task
        assert runtime.holders == set()

    assert turn.id != original
    assert runtime.holders == {turn.id}
    await turn.finish(runtime)
    assert runtime.holders == set()


async def test_first_of_overlapping_interactions_to_return_reclaims_the_hold():
    runtime = ManagedRuntime()
    turn = ManagedBoxTurn('run', 'ctx')
    await turn.bind(runtime, 'run', 'global', 'g1')
    original = turn.id
    async with turn.waiting(runtime):
        assert not runtime.holders
        async with turn.waiting(runtime):
            assert not runtime.holders
        assert runtime.holders == {turn.id} and turn.id != original
    await turn.finish(runtime)
    assert [kind for kind, _ in runtime.calls] == ['retain', 'finish', 'retain', 'finish']


@pytest.mark.parametrize('error', [asyncio.TimeoutError, asyncio.CancelledError])
async def test_lost_retain_reply_is_released_without_claiming_a_successful_bind(error):
    runtime = ManagedRuntime()
    retain = runtime.retain_managed_turn

    async def lose_reply(*args):
        await retain(*args)
        raise error()

    runtime.retain_managed_turn = lose_reply
    turn = ManagedBoxTurn('run', 'ctx')
    with pytest.raises(error):
        await turn.bind(runtime, 'run', 'global', 'g1')
    assert not turn.receipts and runtime.holders == {turn.id}
    await turn.finish(runtime)
    assert not runtime.holders and runtime.calls[-1] == ('finish', turn.id)


@pytest.mark.parametrize('activity', ['bind_only', 'upload_timeout', 'import', 'legacy'])
async def test_only_a_passive_managed_binding_can_skip_run_file_cleanup(activity):
    from langbot.pkg.box.service import BoxService

    runtime = ManagedRuntime(tracked=activity != 'legacy')
    runtime.item['status'] = 'paused'
    runtime.cleanup_run_files = AsyncMock()
    runtime.upload_file = AsyncMock(side_effect=asyncio.TimeoutError)
    box = SimpleNamespace(
        client=runtime,
        managed_admission_required=True,
        allows_workspace_e2b=True,
        require_workspace_sandbox=AsyncMock(return_value='ctx'),
        _query_execution_context=lambda q: 'ctx',
        action_context=lambda c: c,
        ATTACHMENT_MAX_FILES=5,
        ATTACHMENT_MAX_BYTES=1024,
        ATTACHMENT_MAX_TOTAL_BYTES=1024,
        _execute_spec_payload_result=AsyncMock(return_value=SimpleNamespace(ok=True)),
    )
    turn = ManagedBoxTurn('run', 'ctx')
    query = SimpleNamespace(_run_context=RunContext(run_id='run', box=BoxContext(backend='e2b', managed_turn=turn)))
    await RunnerBoxService(box).bind('ctx', query, 'run', 'global')
    if activity == 'upload_timeout':
        with pytest.raises(asyncio.TimeoutError):
            await BoxTransferCoordinator(box).write_input(
                BoxRunGuard(query), '/workspace/inbox/run', 'in.txt', b'x', hashlib.sha256(b'x').hexdigest()
            )
    if activity == 'import':
        run_context(query).box.binding.import_scopes.add('run-import')
    await BoxService.cleanup_run_files(box, query)
    assert [call.args[1] for call in runtime.cleanup_run_files.await_args_list] == {
        'bind_only': [],
        'upload_timeout': ['run'],
        'import': ['run', 'run-import'],
        'legacy': ['run'],
    }[activity]
    await turn.finish(runtime)
    assert not runtime.holders


@pytest.mark.parametrize('cancel,finish_first', [(True, False), (True, True), (False, True)])
async def test_managed_late_receipt(cancel, finish_first):
    from langbot.pkg.box.runner import acquire_run_session

    client = ManagedRuntime()
    turn = ManagedBoxTurn('run', object())
    registered, reply = asyncio.Event(), asyncio.Event()

    async def create(*args, **kwargs):
        result = await client.acquire(*args, **kwargs)
        registered.set()
        await reply.wait()
        return result

    box = SimpleNamespace(client=client, create_session=create)
    query = SimpleNamespace(_run_context=RunContext(box=BoxContext(managed_turn=turn)))
    task = asyncio.create_task(acquire_run_session(box, None, query, {}, 'e2b'))
    await registered.wait()
    if cancel:
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
    try:
        if finish_first:
            await asyncio.wait_for(turn.finish(client), 1)
    finally:
        reply.set()
    with pytest.raises(asyncio.CancelledError if cancel else BoxValidationError):
        await task
    if not finish_first:
        assert turn.receipts == {('global', 'g1', turn.id)}
        await turn.finish(client)
    assert not client.holders and not turn.receipts
    assert client.calls == [('acquire', turn.id), ('finish', turn.id)]


async def test_renewal_tracks_only_live_receipts_and_stops_before_release(monkeypatch):
    from langbot.pkg.box import managed_turn

    monkeypatch.setattr(managed_turn, '_LEASE_SEC', 1)
    renewed = asyncio.Event()
    client = ManagedRuntime()
    client.capabilities = frozenset({'managed_turn_lease'})
    renewals = []

    async def renew(session, generation, token, ctx, *, managed_turn_lease_sec):
        assert (session, generation, managed_turn_lease_sec) == ('global', 'g1', 1)
        assert token in client.holders
        renewals.append(token)
        renewed.set()
        return True

    async def retain(session, generation, token, ctx, *, managed_turn_lease_sec):
        assert managed_turn_lease_sec == 1
        client.holders.add(token)
        return True

    client.renew_managed_turn = renew
    client.retain_managed_turn = retain
    turn = ManagedBoxTurn('run', None)
    try:
        await turn.bind(client, 'run', 'global', 'g1')
        original = turn.id
        await asyncio.wait_for(renewed.wait(), timeout=2)
        assert renewals[0] == original
        async with turn.waiting(client):
            assert not client.holders
            renewed.clear()
            assert not turn._renewals._holds
        await asyncio.wait_for(renewed.wait(), timeout=2)
        assert renewals[-1] == turn.id != original
    finally:
        await turn.finish(client)
    assert not client.holders
    assert turn._renewals._task.done()


async def test_renewal_is_opt_in_even_when_peer_advertises_support_to_old_sdk():
    client = ManagedRuntime()
    client.capabilities = frozenset({'managed_turn_lease'})
    turn = ManagedBoxTurn('run', None)
    await turn.bind(client, 'run', 'global', 'g1')
    assert turn._renewals._task is None
    await turn.finish(client)
    assert not client.holders


async def test_wait_restores_every_acquired_session_including_late_receipt():
    turn = ManagedBoxTurn('run', 'ctx')
    held = set()

    async def retain(session, generation, token, _ctx):
        held.add((session, generation, token))
        return True

    async def release(session, generation, token, _ctx):
        held.remove((session, generation, token))
        return True

    client = SimpleNamespace(retain_managed_turn=retain, finish_managed_turn=release)
    started, deliver = asyncio.Event(), asyncio.Event()

    async def create(token):
        started.set()
        await deliver.wait()
        await retain('c', 'g3', token, 'ctx')
        return dict(managed_turn_tracked=True, session_id='c', session_generation='g3')

    await turn.bind(client, 'run', 'a', 'g1')
    await turn.bind(client, 'run', 'b', 'g2')
    pending = asyncio.create_task(turn.acquire(client, create))
    await asyncio.wait_for(started.wait(), 2)
    async with turn.waiting(client):
        deliver.set()
        await asyncio.wait_for(pending, 2)
        assert not held
    try:
        expected = {('a', 'g1', turn.id), ('b', 'g2', turn.id), ('c', 'g3', turn.id)}
        assert turn.receipts == held == expected
    finally:
        await turn.finish(client)
    assert not held


async def test_renewal_rejection_does_not_leave_a_phantom_hold():
    client = SimpleNamespace(
        capabilities=frozenset({'managed_turn_lease'}),
        retain_managed_turn=AsyncMock(return_value=True),
        renew_managed_turn=AsyncMock(return_value=False),
        finish_managed_turn=AsyncMock(return_value=True),
    )
    turn = ManagedBoxTurn('run', 'ctx')
    try:
        await turn.bind(client, 'run', 'a', 'g1')
        receipt = ('a', 'g1', turn.id)
        await turn._renewals._renew(receipt, client, turn.context)
        # A negative renewal response must not silently turn the next explicit
        # bind into a success using the stale local receipt.
        client.retain_managed_turn.return_value = False
        with pytest.raises(BoxValidationError):
            await turn.bind(client, 'run', 'a', 'g1')
        assert client.retain_managed_turn.await_count == 2
    finally:
        await turn.finish(client)
