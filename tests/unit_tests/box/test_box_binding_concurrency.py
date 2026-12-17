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
        a, b = make_query(1), make_query(2)
        for query in (a, b):
            item = await runner.acquire(BOX_CONTEXT, {'reuse_key': 'shared'})
            object.__setattr__(query, '_box_binding', None)
            await runner.bind(BOX_CONTEXT, query, str(query.query_id), item['id'])
        execute = backend.exec

        async def timeout(session, spec):
            result = await execute(session, spec)
            if spec.cmd == 'slow':
                return result.model_copy(update={'status': BoxExecutionStatus.TIMED_OUT})
            return result

        backend.exec = timeout
        yield service, backend, runtime, a, b
    finally:
        await service.shutdown()


async def test_sibling_timeout_recovery(siblings):
    service, backend, runtime, a, b = siblings
    assert (await service.execute_tool({'command': 'slow'}, a))['status'] == 'timed_out'
    async with a._box_binding.lock:
        results = await asyncio.wait_for(
            asyncio.gather(*(service.execute_tool({'command': 'next'}, query) for query in (a, b, b))), 2
        )
    assert all(r['ok'] for r in results)
    assert a._box_binding.session_generation == b._box_binding.session_generation
    assert len(backend.start_calls) == 2 and len(backend.exec_calls) == 4
    await runtime.delete_session(b._box_binding.session_id)
    with pytest.raises(BoxSessionNotFoundError):
        await service.execute_tool({'command': 'deleted'}, b)


async def test_timeout_recovery_propagates_localized_errors(siblings):
    service, _, _, query, _ = siblings
    binding = query._box_binding
    with language_scope('zh_Hans'):
        with pytest.raises(BoxValidationError, match='已失效的沙箱会话与当前绑定的会话不一致'):
            await service._recover_timed_out_binding(query, binding, retired_generation='unrelated')
        binding.timeout_recovery_supported = False
        binding.timed_out_reset = True
        with pytest.raises(BoxSessionNotFoundError, match='当前绑定的沙箱会话已不可用'):
            await service.execute_tool({'command': 'next'}, query)


async def test_legacy_timeout_does_not_reacquire_for_commands_or_attachments(siblings):
    service, backend, _, query, _ = siblings
    binding = query._box_binding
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
    service.materialize_inbound_attachments = AsyncMock()
    object.__setattr__(query, '_input_components', {'a': File(name='a.txt', base64='YQ==')})

    with pytest.raises(BoxSessionNotFoundError, match='start a new run'):
        await service.execute_tool({'command': 'next'}, query)
    with pytest.raises(BoxSessionNotFoundError, match='start a new run'):
        await RunnerBoxService(service).import_attachments(query, ['a'])

    service.create_session.assert_not_called()
    service.materialize_inbound_attachments.assert_not_called()
    assert binding.session_generation == original and binding.timed_out_reset
    assert len(backend.exec_calls) == 1


@pytest.mark.parametrize('immediate', [False, True])
async def test_timeout_recovery_invalidates_imported_attachments(siblings, immediate):
    service, _, _, query, _ = siblings
    runner = RunnerBoxService(service)
    binding = query._box_binding
    original = binding.session_generation
    object.__setattr__(query, '_input_components', {'a': File(name='a.txt', base64='YQ==')})
    upload = service.materialize_inbound_attachments = AsyncMock(return_value=[{'path': '/workspace/a.txt'}])
    await runner.import_attachments(query, ['a'])
    assert binding.imported_generation == original and 'a' in binding.imported
    assert (await service.execute_tool({'command': 'slow'}, query))['status'] == 'timed_out'
    assert binding.timed_out_reset
    if not immediate:
        await service.execute_tool({'command': 'next'}, query)
        assert binding.imported == {} and binding.imported_generation == binding.session_generation
    await runner.import_attachments(query, ['a'])
    assert binding.session_generation != original and not binding.timed_out_reset
    assert binding.imported_generation == binding.session_generation
    assert [call.args[0]._box_binding.session_generation for call in upload.await_args_list] == [
        original,
        binding.session_generation,
    ]


@pytest.mark.parametrize('change_again', [False, True])
async def test_inflight_import_discards_stale_upload_and_retries_once(siblings, change_again):
    service, _, _, query, _ = siblings
    binding = query._box_binding
    original = binding.session_generation
    object.__setattr__(query, '_input_components', {'a': File(name='a.txt', base64='YQ==')})
    started, release = asyncio.Event(), asyncio.Event()
    generations = []

    async def upload(transfer):
        generation = transfer._box_binding.session_generation
        generations.append(generation)
        if generation == original:
            started.set()
            await release.wait()
        elif change_again:
            binding.session_generation = 'g3'
        return [{'path': f'/workspace/{generation}'}]

    service.materialize_inbound_attachments = upload
    with language_scope('zh_Hans'):
        task = asyncio.create_task(RunnerBoxService(service).import_attachments(query, ['a']))
    await asyncio.wait_for(started.wait(), 2)
    binding.session_generation = binding.imported_generation = 'g2'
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
    binding = query._box_binding
    original = binding.session_generation
    object.__setattr__(query, '_input_components', {'a': File(name='a.txt', base64='YQ==')})
    generations = []

    async def upload(transfer):
        generation = transfer._box_binding.session_generation
        generations.append(generation)
        if generation == original:
            if migrated:
                binding.recovered_generations[original] = 'g2'
                binding.session_generation = 'g2'
            raise BoxSessionNotFoundError('gone')
        return [{'path': f'/workspace/{generation}'}]

    service.materialize_inbound_attachments = upload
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
    old = a._box_binding.session_generation
    create = service.create_session

    async def close(*args, **kwargs):
        result = await create(*args, **kwargs)
        a._box_binding.outputs.closed = True
        return result

    service.create_session = close
    with pytest.raises(BoxValidationError):
        await service.execute_tool({'command': 'closed'}, a)
    assert a._box_binding.session_generation == old and len(backend.exec_calls) == 1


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
