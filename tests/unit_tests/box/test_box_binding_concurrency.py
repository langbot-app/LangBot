from dataclasses import replace
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.api.entities.builtin.platform.message import File
from langbot_plugin.box.errors import (
    BoxExecutionOutcomeUnknownError,
    BoxSessionNotFoundError,
    BoxSessionRetiredByTimeoutError,
    BoxValidationError,
)
from langbot_plugin.box.models import BoxExecutionStatus
from langbot_plugin.box.runtime import BoxRuntime

from langbot.pkg.agent.runner.run_context import run_context
from langbot.pkg.box.runner import RunnerBoxService
from langbot.pkg.box.service import BoxService
from langbot.pkg.i18n import language_scope
from tests.utils.box import BOX_CONTEXT, FakeBackend, InProcessBoxRuntimeClient, make_app, make_query


@pytest.fixture
async def siblings():
    logger = Mock()
    backend = FakeBackend(logger)
    backend.name = 'docker'
    runtime = BoxRuntime(logger, backends=[backend])
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()
    try:
        runner = RunnerBoxService(service)
        a, b = make_query(1, bound=False), make_query(2, bound=False)
        for query in (a, b):
            item = await runner.acquire(BOX_CONTEXT, {'reuse_key': 'shared'})
            await runner.bind(BOX_CONTEXT, query, str(query.query_id), item['id'])
        execute = backend.exec

        async def timeout(session, spec):
            result = await execute(session, spec)
            if spec.cmd == 'slow':
                return result.model_copy(update={'status': BoxExecutionStatus.TIMED_OUT})
            return result

        backend.exec = timeout
        try:
            yield service, backend, runtime, a, b
        finally:
            run_context(a).release()
            run_context(b).release()
    finally:
        await service.shutdown()


async def test_sibling_timeout_recovery(siblings):
    service, backend, runtime, a, b = siblings
    assert (await service.execute_tool({'command': 'slow'}, a))['status'] == 'timed_out'
    async with run_context(a).outputs.lock:
        results = await asyncio.wait_for(
            asyncio.gather(*(service.execute_tool({'command': 'next'}, query) for query in (a, b, b))), 2
        )
    assert all(r['ok'] for r in results)
    assert run_context(a).box.binding.session_generation == run_context(b).box.binding.session_generation
    assert len(backend.start_calls) == 2 and len(backend.exec_calls) == 4
    await runtime.delete_session(run_context(b).box.binding.session_id)
    with pytest.raises(BoxSessionNotFoundError):
        await service.execute_tool({'command': 'deleted'}, b)


def _attach_file_plan(query, refs):
    state = run_context(query)
    sandbox = state.ensure_box()
    sandbox.file_plan = RunnerBoxService.plan_files(query, sandbox.binding.run_id, refs)
    return sandbox.file_plan


def test_planning_destinations_does_not_attach_a_box_or_fetch_inputs():
    query = make_query(bound=False)
    state = run_context(query)
    state.inputs.register(query, {'source': File(name='report.txt', base64='YQ==')})
    plan = RunnerBoxService.plan_files(query, 'planned-run', ['source'])
    assert plan.inputs['source'].endswith('/report.txt')
    assert plan.outbox == '/workspace/outbox/planned-run'
    assert state.box is None and state.inputs.spool is None
    assert state.outputs is None


async def test_planned_inputs_and_outbox_follow_the_verified_generation(siblings):
    service, backend, _, query, _ = siblings
    state = run_context(query)
    runner = RunnerBoxService(service)
    state.inputs.register(query, {'a': File(name='../same file.txt', base64='YQ=='), 'b': File(name='same file.txt')})
    run_id = state.box.binding.run_id
    plan = _attach_file_plan(query, ['a', 'b'])
    await runner.open(BOX_CONTEXT, query, run_id, {'reuse_key': 'shared', 'options': {'run_files': True}})
    source = plan.inputs['a']
    assert source.endswith('/same_file.txt') and plan.inputs['b'] != source
    assert not state.box.binding.imported and state.inputs.spool is None

    upload = service.client.upload_file = AsyncMock()
    setup = service.client.execute_file_operation = AsyncMock(
        return_value=Mock(ok=True, file_result={'ok': True, 'op': 'ensure_outbox', 'files': []})
    )
    await service.execute_tool({'command': 'echo unrelated'}, query)
    await service.execute_tool({'command': f'echo {source}.bak'}, query)
    await service.execute_tool({'command': f'echo /copy{source} {plan.outbox}-other'}, query)
    upload.assert_not_awaited()
    setup.assert_not_awaited()

    command = f'cp "{source}" "{plan.outbox}/copy.txt"'
    first = state.box.binding.session_generation
    await asyncio.gather(*(service.execute_tool({'command': command}, query) for _ in range(3)))
    assert list(state.box.binding.imported) == ['a']
    upload.assert_awaited_once()
    setup.assert_awaited_once()
    assert setup.await_args.args[0].cmd == '' and not setup.await_args.args[0].env
    assert setup.await_args.args[1].io_scope == run_id
    assert (await service.execute_tool({'command': 'slow'}, query))['status'] == 'timed_out'
    await service.execute_tool({'command': command}, query)
    second = state.box.binding.session_generation
    assert first != second
    assert [call.args[0].expected_session_generation for call in setup.await_args_list] == [first, second]
    assert [call.kwargs['expected_session_generation'] for call in upload.await_args_list] == [first, second]
    assert [cmd for _, cmd in backend.exec_calls].count(command) == 4


async def test_planned_input_copy_failure_can_retry_but_unknown_command_is_not_replayed(siblings):
    service, backend, _, query, _ = siblings
    state = run_context(query)
    state.inputs.register(query, {'a': File(name='source.txt', base64='YQ==')})
    plan = _attach_file_plan(query, ['a'])
    state.box.binding.use_planned_files = True
    source = plan.inputs['a']
    upload = service.materialize_inbound_attachment = AsyncMock(side_effect=[None, {'path': source}])
    command = {'command': 'cat "$INPUT"', 'env': {'INPUT': source}}
    with pytest.raises(BoxValidationError, match='Failed to import'):
        await service.execute_tool(command, query)
    assert not backend.exec_calls
    assert (await service.execute_tool(command, query))['ok']
    assert upload.await_count == 2
    service.client.execute = AsyncMock(side_effect=BoxExecutionOutcomeUnknownError('lost command receipt'))
    with pytest.raises(BoxExecutionOutcomeUnknownError):
        await service.execute_tool(command, query)
    service.client.execute.assert_awaited_once()
    assert upload.await_count == 2


@pytest.mark.parametrize('name', ['📄..', '📄.', '图' * 100])
async def test_unsafe_display_name_cannot_block_read_only_planning_or_change_the_upload_path(siblings, name):
    service, _, _, query, _ = siblings
    state = run_context(query)
    state.inputs.register(query, {'a': File(name=name, base64='YQ==')})
    plan = _attach_file_plan(query, ['a'])
    target = plan.inputs['a']
    assert target.endswith('/file_1.bin') and state.inputs.spool is None
    upload = service.client.upload_file = AsyncMock()
    state.box.binding.use_planned_files = True
    assert (await service.execute_tool({'command': f'cat {target}'}, query))['ok']
    assert upload.await_args.args[1] == target


async def test_invalid_outbox_receipt_stops_before_dispatch_and_can_retry_without_inputs(siblings):
    service, backend, _, query, _ = siblings
    state = run_context(query)
    plan = _attach_file_plan(query, [])
    state.box.binding.use_planned_files = True
    setup = service.client.execute_file_operation = AsyncMock(
        side_effect=[
            Mock(ok=True, file_result={'ok': True, 'op': 'snapshot', 'files': []}),
            Mock(ok=True, file_result={'ok': True, 'op': 'ensure_outbox', 'files': []}),
        ]
    )
    params = {'command': 'echo ready > output.txt', 'workdir': plan.outbox}
    with pytest.raises(BoxValidationError, match='directory receipt'):
        await service.execute_tool(params, query)
    assert not backend.exec_calls
    assert (await service.execute_tool(params, query))['ok']
    assert setup.await_count == 2 and len(backend.exec_calls) == 1


async def test_outbox_timeout_retires_generation_before_next_first_upload(siblings):
    service, backend, _, query, _ = siblings
    state = run_context(query)
    state.inputs.register(query, {'a': File(name='next.txt', base64='YQ==')})
    plan = _attach_file_plan(query, ['a'])
    state.box.binding.use_planned_files = True
    first = state.box.binding.session_generation

    async def timeout_setup(spec, request, *, action_context):
        assert request.op == 'ensure_outbox'
        return await service.client.execute(spec.model_copy(update={'cmd': 'slow'}), action_context=action_context)

    service.client.execute_file_operation = timeout_setup
    upload = service.client.upload_file = AsyncMock()
    with pytest.raises(BoxValidationError, match='prepare the run output'):
        await service.execute_tool({'command': f'echo ready > {plan.outbox}/result'}, query)
    assert state.box.binding.timed_out_reset
    assert [cmd for _, cmd in backend.exec_calls] == ['slow']
    upload.assert_not_awaited()
    command = f'cat {plan.inputs["a"]}'
    assert (await service.execute_tool({'command': command}, query))['ok']
    assert state.box.binding.session_generation != first
    upload.assert_awaited_once()
    assert upload.await_args.kwargs['expected_session_generation'] == state.box.binding.session_generation
    assert [cmd for _, cmd in backend.exec_calls] == ['slow', command]


async def test_older_sdk_without_scoped_outbox_keeps_explicit_imports(siblings, monkeypatch):
    from langbot_plugin.box import client

    _, _, _, query, _ = siblings
    monkeypatch.delattr(client, 'EnsureOutbox')
    state = run_context(query)
    assert RunnerBoxService.plan_files(query, state.box.binding.run_id, []) is None
    assert state.box.file_plan is None


async def test_unplanned_run_cannot_request_implicit_import(siblings):
    service, _, _, query, _ = siblings
    state = run_context(query)
    with pytest.raises(BoxValidationError, match='No file plan'):
        await RunnerBoxService(service).open(
            BOX_CONTEXT, query, state.box.binding.run_id, {'reuse_key': 'shared', 'options': {'run_files': True}}
        )
    assert not state.box.binding.use_planned_files


async def test_timeout_recovery_propagates_localized_errors(siblings):
    service, _, _, query, _ = siblings
    binding = run_context(query).box.binding
    with language_scope('zh_Hans'):
        with pytest.raises(BoxValidationError, match='已失效的沙箱会话与当前绑定的会话不一致'):
            await service._recover_timed_out_binding(query, binding, retired_generation='unrelated')
        binding.timeout_recovery_supported = False
        binding.timed_out_reset = True
        with pytest.raises(BoxSessionNotFoundError, match='当前绑定的沙箱会话已不可用'):
            await service.execute_tool({'command': 'next'}, query)


async def test_legacy_timeout_does_not_reacquire_for_commands_or_attachments(siblings):
    service, backend, _, query, _ = siblings
    binding = run_context(query).box.binding
    original = binding.session_generation
    binding.timeout_recovery_supported = False
    assert (await service.execute_tool({'command': 'slow'}, query))['status'] == 'timed_out'
    assert binding.timed_out_reset
    service.create_session = AsyncMock(
        return_value={
            'session_id': binding.session_id,
            'session_generation': 'unrelated',
            'backend_name': 'docker',
        }
    )
    service.materialize_inbound_attachment = AsyncMock()
    run_context(query).inputs.register(query, {'a': File(name='a.txt', base64='YQ==')})

    with pytest.raises(BoxSessionNotFoundError, match='start a new run'):
        await service.execute_tool({'command': 'next'}, query)
    with pytest.raises(BoxSessionNotFoundError, match='start a new run'):
        await RunnerBoxService(service).import_attachments(query, ['a'])

    service.create_session.assert_not_called()
    service.materialize_inbound_attachment.assert_not_called()
    assert binding.session_generation == original and binding.timed_out_reset
    assert len(backend.exec_calls) == 1


@pytest.mark.parametrize('immediate', [False, True])
async def test_timeout_recovery_restores_imported_attachments_before_next_tool(siblings, immediate):
    service, _, _, query, _ = siblings
    runner = RunnerBoxService(service)
    binding = run_context(query).box.binding
    original = binding.session_generation
    run_context(query).inputs.register(query, {'a': File(name='a.txt', base64='YQ==')})
    upload = service.client.upload_file = AsyncMock()
    await runner.import_attachments(query, ['a'])
    assert binding.imported_generation == original and 'a' in binding.imported
    assert (await service.execute_tool({'command': 'slow'}, query))['status'] == 'timed_out'
    assert binding.timed_out_reset
    if not immediate:
        await service.execute_tool({'command': 'next'}, query)
        assert binding.imported['a']['path'] == upload.await_args.args[1]
        assert binding.imported_generation == binding.session_generation
    await runner.import_attachments(query, ['a'])
    assert binding.session_generation != original and not binding.timed_out_reset
    assert binding.imported_generation == binding.session_generation
    assert [call.kwargs['expected_session_generation'] for call in upload.await_args_list] == [
        original,
        binding.session_generation,
    ]


async def test_sibling_restores_only_its_selected_input_once_before_retry(siblings):
    service, backend, _, a, b = siblings
    run_context(b).inputs.register(b, {'a': File(name='a.txt', base64='YQ=='), 'b': File(name='b.txt')})
    upload = service.client.upload_file = AsyncMock()
    runner = RunnerBoxService(service)
    result = await runner.import_attachments(b, ['a'])
    first = run_context(b).box.binding.handle
    assert (await service.execute_tool({'command': 'slow'}, a))['status'] == 'timed_out'
    started, proceed = asyncio.Event(), asyncio.Event()

    async def hold(*args, **kwargs):
        started.set()
        await proceed.wait()

    upload.side_effect = hold
    async with run_context(b).outputs.lock:  # output delivery may hold this lock while the session changes
        calls = asyncio.gather(*(service.execute_tool({'command': 'next'}, b) for _ in range(2)))
        try:
            await asyncio.wait_for(started.wait(), 3)
            assert [cmd for _, cmd in backend.exec_calls] == ['slow']
        finally:
            proceed.set()
        assert all(item['ok'] for item in await asyncio.wait_for(calls, 3))
    assert upload.await_count == 2
    assert all(call.args[1:] == (result['items'][0]['path'], b'a') for call in upload.await_args_list)
    assert upload.await_args.kwargs['expected_session_generation'] == run_context(b).box.binding.handle.generation
    assert run_context(b).box.binding.handle != first
    assert run_context(b).box.binding.handle.scope == first.scope
    assert [cmd for _, cmd in backend.exec_calls] == ['slow', 'next', 'next']


@pytest.mark.parametrize('failure', [OSError, asyncio.CancelledError])
async def test_incomplete_input_restore_retries_only_missing_ref_on_existing_generation(siblings, failure):
    service, backend, _, query, _ = siblings
    run_context(query).inputs.register(query, {'a': File(name='a.txt'), 'b': File(name='b.txt')})
    runner = RunnerBoxService(service)
    first = {'path': '/workspace/a.txt'}
    second = {'path': '/workspace/b.txt'}
    upload = service.materialize_inbound_attachment = AsyncMock(
        side_effect=[first, second, first, failure('interrupted'), second, first, second]
    )
    await runner.import_attachments(query, ['a', 'b'])
    await service.execute_tool({'command': 'slow'}, query)
    with pytest.raises(failure):
        await service.execute_tool({'command': 'must-not-run'}, query)
    binding = run_context(query).box.binding
    recovered = binding.handle
    assert not binding.timed_out_reset and set(binding.pending_inputs) == {'b'}
    assert list(binding.imported) == ['a']
    await service.execute_tool({'command': 'next'}, query)
    assert binding.handle == recovered and not binding.pending_inputs
    assert upload.await_count == 5 and len(backend.start_calls) == 2
    await service.execute_tool({'command': 'slow'}, query)
    await service.execute_tool({'command': 'again'}, query)
    assert binding.handle != recovered and upload.await_count == 7
    assert [cmd for _, cmd in backend.exec_calls] == ['slow', 'next', 'slow', 'again']


async def test_input_restore_rejects_snapshot_digest_mismatch_before_upload_or_execution(siblings):
    service, backend, _, query, _ = siblings
    component = File(name='a.txt', base64='YQ==')
    run_context(query).inputs.register(query, {'a': component})
    upload = service.client.upload_file = AsyncMock()
    await RunnerBoxService(service).import_attachments(query, ['a'])
    await service.execute_tool({'command': 'slow'}, query)
    binding = run_context(query).box.binding
    binding.input_digests[binding.input_scope('a')] = '0' * 64
    with pytest.raises(BoxValidationError, match='could not be restored'):
        await service.execute_tool({'command': 'must-not-run'}, query)
    assert upload.await_count == 1
    assert [cmd for _, cmd in backend.exec_calls] == ['slow']


@pytest.mark.parametrize('change', ['close', 'replace', 'timeout'])
async def test_retained_input_restore_rechecks_target_after_authorization(siblings, change):
    service, _, _, query, _ = siblings
    state = run_context(query)
    binding = state.box.binding
    state.inputs.register(query, {'a': File(name='a.txt', base64='YQ==')})
    service.client.upload_file = AsyncMock()
    download = service.client.download_file = AsyncMock(return_value=b'a')
    runner = RunnerBoxService(service)
    await runner.import_attachments(query, ['a'])
    binding.spec['durable_workspace'] = 'assistant'
    binding.pending_inputs.update(binding.imported)
    binding.imported.clear()

    async def authorize(context):
        if change == 'close':
            state.close()
        elif change == 'timeout':
            binding.timed_out_reset = True
        else:
            binding.handle = replace(binding.handle, generation='successor')
        return context

    service.require_workspace_sandbox = authorize
    async with binding.recovery_lock:
        with pytest.raises((BoxValidationError, BoxSessionNotFoundError)):
            await runner.restore_pending_inputs(query, binding)
    download.assert_not_awaited()
    assert not binding.imported and set(binding.pending_inputs) == {'a'}


async def test_retained_workspace_verifies_input_and_never_overwrites_an_edit(siblings):
    service, _, _, query, _ = siblings
    binding = run_context(query).box.binding
    run_context(query).inputs.register(query, {'a': File(name='a.txt', base64='YQ==')})
    upload = service.client.upload_file = AsyncMock()
    service.client.download_file = AsyncMock(side_effect=[b'edited', b'a'])
    runner = RunnerBoxService(service)
    await runner.import_attachments(query, ['a'])
    binding.spec['durable_workspace'] = 'assistant'
    binding.pending_inputs.update(binding.imported)
    binding.imported.clear()
    async with binding.recovery_lock:
        with pytest.raises(BoxValidationError, match='could not be restored'):
            await runner.restore_pending_inputs(query, binding)
        assert not binding.imported
        await runner.restore_pending_inputs(query, binding)
    assert set(binding.imported) == {'a'} and not binding.pending_inputs
    assert upload.await_count == 1


@pytest.mark.parametrize('retained', [True, False, None])
async def test_managed_opensandbox_uses_runtime_retention_receipt_for_restore(siblings, retained, monkeypatch):
    service, _, _, query, _ = siblings
    binding = run_context(query).box.binding
    run_context(query).inputs.register(query, {'a': File(name='a.txt', base64='YQ==')})
    upload = service.client.upload_file = AsyncMock()
    download = service.client.download_file = AsyncMock(return_value=b'a')
    runner = RunnerBoxService(service)
    await runner.import_attachments(query, ['a'])
    monkeypatch.setattr(type(service), 'managed_admission_required', True)
    binding.handle = replace(binding.handle, backend='opensandbox')
    binding.timed_out_reset = True
    successor = {
        'session_id': binding.session_id,
        'session_generation': 'new',
        'backend_name': 'opensandbox',
    }
    if retained is not None:
        successor['retains_workspace_on_timeout'] = retained
    service.create_session = AsyncMock(return_value=successor)
    await service._recover_timed_out_binding(query, binding)
    assert set(binding.imported) == {'a'} and not binding.pending_inputs
    assert download.await_count == int(retained is not False)
    assert upload.await_count == 1 + int(retained is False)


@pytest.mark.parametrize('change_again', [False, True])
async def test_inflight_import_discards_stale_upload_and_retries_once(siblings, change_again):
    service, _, _, query, _ = siblings
    binding = run_context(query).box.binding
    original = binding.session_generation
    run_context(query).inputs.register(query, {'a': File(name='a.txt', base64='YQ==')})
    started, release = asyncio.Event(), asyncio.Event()
    generations = []

    async def upload(transfer, ref, component):
        assert transfer is query and ref == 'a'
        generation = run_context(transfer).box.binding.session_generation
        generations.append(generation)
        if generation == original:
            started.set()
            await release.wait()
        elif change_again:
            binding.handle = replace(binding.handle, generation='g3')
        return {'path': f'/workspace/{generation}'}

    service.materialize_inbound_attachment = upload
    with language_scope('zh_Hans'):
        task = asyncio.create_task(RunnerBoxService(service).import_attachments(query, ['a']))
    await asyncio.wait_for(started.wait(), 2)
    binding.imported_generation = 'g2'
    binding.handle = replace(binding.handle, generation='g2')
    binding.imported.clear()
    release.set()
    if change_again:
        with pytest.raises(BoxValidationError, match='导入附件期间，沙箱会话已被替换。'):
            await task
        assert not binding.imported
    else:
        entry = {'id': 'a', 'path': '/workspace/g2'}
        assert await task == {'items': [entry]}
        assert binding.imported == {'a': entry}
    assert generations == [original, 'g2']


@pytest.mark.parametrize('migrated', [False, True])
async def test_missing_session_during_upload_requires_timeout_successor(siblings, migrated):
    service, _, _, query, _ = siblings
    binding = run_context(query).box.binding
    original = binding.session_generation
    run_context(query).inputs.register(query, {'a': File(name='a.txt', base64='YQ==')})
    generations = []

    async def upload(transfer, ref, component):
        assert transfer is query and ref == 'a'
        generation = run_context(transfer).box.binding.session_generation
        generations.append(generation)
        if generation == original:
            if migrated:
                binding.recovered_generations[original] = 'g2'
                binding.handle = replace(binding.handle, generation='g2')
            raise BoxSessionNotFoundError('gone')
        return {'path': f'/workspace/{generation}'}

    service.materialize_inbound_attachment = upload
    runner = RunnerBoxService(service)
    if migrated:
        entry = {'id': 'a', 'path': '/workspace/g2'}
        assert await runner.import_attachments(query, ['a']) == {'items': [entry]}
        assert generations == [original, 'g2']
        assert binding.imported_generation == 'g2' and binding.imported == {'a': entry}
    else:
        with pytest.raises(BoxSessionNotFoundError, match='gone'):
            await runner.import_attachments(query, ['a'])
        assert generations == [original] and not binding.imported


async def test_close_during_recovery(siblings):
    service, backend, _, a, _ = siblings
    await service.execute_tool({'command': 'slow'}, a)
    old = run_context(a).box.binding.session_generation
    create = service.create_session

    async def close(*args, **kwargs):
        result = await create(*args, **kwargs)
        run_context(a).outputs.closed = True
        return result

    service.create_session = close
    with pytest.raises(BoxValidationError):
        await service.execute_tool({'command': 'closed'}, a)
    assert run_context(a).box.binding.session_generation == old and len(backend.exec_calls) == 1


async def test_cleanup_defers_cancellation(siblings):
    service, _, _, a, _ = siblings
    started, release = asyncio.Event(), asyncio.Event()

    async def cleanup(*args, **kwargs):
        started.set()
        await release.wait()

    service.client.cleanup_run_files = cleanup
    task = asyncio.create_task(service.cleanup_run_files(a))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize('stage', ['_verify_cloud_runtime', '_sync_runtime_max_sessions'])
async def test_disconnect_during_reconnect(siblings, monkeypatch, stage):
    service, *_ = siblings
    connector = Mock(reconnect=AsyncMock())
    monkeypatch.setattr(asyncio, 'sleep', AsyncMock())

    async def interrupt(*args):
        if connector.reconnect.await_count == 1:
            await service._on_runtime_disconnect(connector)
            assert not service._available

    monkeypatch.setattr(service, stage, interrupt)
    await service._on_runtime_disconnect(connector)
    await service._reconnect_task
    assert connector.reconnect.await_count == 2 and service._available


@pytest.mark.parametrize(
    'error',
    [
        BoxExecutionOutcomeUnknownError('lost response'),
        BoxSessionRetiredByTimeoutError('other generation', retired_generation='unrelated'),
    ],
)
async def test_unconfirmed_retirement_never_replays(siblings, error):
    service, _, _, a, _ = siblings
    service.client.execute = AsyncMock(side_effect=error)
    service.create_session = AsyncMock()
    with pytest.raises(type(error)) as raised:
        await service.execute_tool({'command': 'once'}, a)
    assert raised.value is error
    service.client.execute.assert_awaited_once()
    service.create_session.assert_not_awaited()


async def test_backend_reply_cannot_repopulate_cache_after_disconnect(siblings):
    service, *_ = siblings
    connector = Mock(reconnect=AsyncMock())

    async def stale_info():
        await service._on_runtime_disconnect(connector)
        return {'available': True, 'name': 'old'}

    service.client.get_backend_info = stale_info
    assert not (await service.get_backend_status())['available']
    assert service._runtime_backend_info is None


async def test_concurrent_max_sessions_updates_cannot_lower_limit(siblings):
    service, *_ = siblings
    started, release = asyncio.Event(), asyncio.Event()

    async def init(config):
        started.set()
        await release.wait()

    service.client.init = AsyncMock(side_effect=init)
    high = asyncio.create_task(service._sync_runtime_max_sessions(256))
    await asyncio.wait_for(started.wait(), 2)
    low = asyncio.create_task(service._sync_runtime_max_sessions(128))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(high, low)
    service.client.init.assert_awaited_once()
    assert service._runtime_max_sessions == 256


@pytest.mark.parametrize('bind_first', [False, True])
async def test_run_reacquire_cannot_allocate_an_unbindable_successor(siblings, bind_first):
    service, backend, runtime, _, _ = siblings
    runner = RunnerBoxService(service)
    query = make_query(23, bound=False)
    request = {'reuse_key': 'same-key'}
    item = await runner.acquire(BOX_CONTEXT, request, query)
    if bind_first:
        await runner.bind(BOX_CONTEXT, query, 'run', item['id'])
    assert (await runner.acquire(BOX_CONTEXT, request, query))['id'] == item['id']
    await runtime.delete_session(item['id'])
    starts = len(backend.start_calls)
    with pytest.raises((BoxSessionNotFoundError, BoxValidationError)):
        await runner.acquire(BOX_CONTEXT, request, query)
    assert len(backend.start_calls) == starts
    assert item['id'] not in runtime._sessions
    # Unrelated keys are still allowed, and a fresh run may reuse the expired name.
    assert (await runner.acquire(BOX_CONTEXT, {'reuse_key': 'other-key'}, query))['id'] != item['id']
    fresh = make_query(24, bound=False)
    assert (await runner.acquire(BOX_CONTEXT, request, fresh))['id'] == item['id']


async def test_reacquire_after_timeout_preserves_the_conditional_recovery_path(siblings):
    service, backend, runtime, _, _ = siblings
    runner = RunnerBoxService(service)
    query = make_query(25, bound=False)
    request = {'reuse_key': 'retry-key'}
    item = await runner.acquire(BOX_CONTEXT, request, query)
    await runner.bind(BOX_CONTEXT, query, 'run', item['id'])
    assert (await service.execute_tool({'command': 'slow'}, query))['status'] == 'timed_out'
    starts = len(backend.start_calls)
    with pytest.raises((BoxSessionNotFoundError, BoxValidationError)):
        await runner.acquire(BOX_CONTEXT, request, query)
    assert len(backend.start_calls) == starts
    assert (await service.execute_tool({'command': 'next'}, query))['ok']
    assert len(backend.start_calls) == starts + 1
    assert (await runner.acquire(BOX_CONTEXT, request, query))['id'] == item['id']
    assert run_context(query).box.binding.session_generation == runtime.get_session(item['id'])['session_generation']
