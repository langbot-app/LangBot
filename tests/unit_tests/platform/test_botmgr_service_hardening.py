import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.api.http.service.bot_errors import BotApplyError
from langbot.pkg.core.taskmgr import AsyncTaskManager
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.errors.platform import AdapterConfigurationError
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.platform import botmgr
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


OWNER = ExecutionContext('instance', 'workspace-a', 1)
OTHER = ExecutionContext('instance', 'workspace-b', 1)


class ProbeAdapter:
    def __init__(self, config, logger):
        self.listeners = {}
        self.run_async = AsyncMock(return_value=None)
        self.kill = AsyncMock(side_effect=self.listeners.clear)

    def register_listener(self, event_type, listener):
        self.listeners[event_type] = listener


@pytest.fixture
async def service():
    engine = create_async_engine('sqlite+aiosqlite://')
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(data={}),
        event_loop=asyncio.get_running_loop(),
        logger=Mock(),
        alert_service=Mock(),
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=OWNER)),
        pipeline_service=SimpleNamespace(get_pipelines=AsyncMock(return_value=[{'uuid': 'default'}])),
        sess_mgr=SimpleNamespace(session_list=[]),
    )
    ap.persistence_mgr = PersistenceManager(ap)
    ap.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    ap.task_mgr = AsyncTaskManager(ap)
    ap.platform_mgr = botmgr.PlatformManager(ap)
    ap.platform_mgr.adapter_dict['probe'] = ProbeAdapter
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Bot.__table__.create)
        yield BotService(ap)
    finally:
        await ap.platform_mgr.shutdown()
        await engine.dispose()


async def create(service, *, enabled=False, config=None):
    return await service.create_bot(
        OWNER,
        {
            'adapter': 'probe',
            'name': 'Probe',
            'adapter_config': {'auth': {'token': 'test-value'}} if config is None else config,
            'enable': enabled,
        },
    )


async def test_enabled_create_starts_one_adapter_including_after_its_startup_task_returns(service):
    bot_id = await create(service, enabled=True)
    runtime = await service.ap.platform_mgr.get_bot_by_uuid(OWNER, bot_id)
    assert runtime.task_wrapper is not None
    await runtime.task_wrapper.task
    await asyncio.gather(runtime.run(), service.ap.platform_mgr.run())
    await service.ap.task_mgr.wait_all()

    runtime.adapter.run_async.assert_awaited_once_with()
    assert len(service.ap.task_mgr.tasks) == 1


@pytest.mark.parametrize('legacy', [False, True])
async def test_lark_sdk_reconnect_controls_runtime_health(service, legacy):
    from langbot.pkg.platform.adapters.lark.adapter import LarkAdapter
    from langbot.pkg.platform.sources.lark import LarkAdapter as LegacyLarkAdapter

    entered = asyncio.Event()
    handshake = asyncio.Event()
    client = SimpleNamespace()
    adapter = ProbeAdapter({}, None)
    adapter.bot = client
    adapter.bot_account_id = 'local'
    adapter.startup_returns_when_connected = True
    adapter.bind_runtime = lambda runtime: (LegacyLarkAdapter if legacy else LarkAdapter).bind_runtime(adapter, runtime)

    async def start():
        entered.set()
        await handshake.wait()

    adapter.run_async.side_effect = start
    service.ap.discover = SimpleNamespace(get_components_by_kind=lambda _: [])
    service.ap.platform_mgr.adapter_dict['probe'] = lambda *_: adapter
    bot_id = await create(service, enabled=True)
    runtime = await service.ap.platform_mgr.get_bot_by_uuid(OWNER, bot_id)

    async def status():
        info = await service.get_runtime_bot_info(OWNER, bot_id)
        return info['adapter_runtime_values']['status']

    await asyncio.wait_for(entered.wait(), 1)
    assert await status() == 'starting'
    client.on_reconnecting()
    assert await status() == 'retrying'
    assert runtime.last_adapter_error == 'connection lost'
    client.on_reconnected()
    handshake.set()
    await runtime.task_wrapper.task
    assert await status() == 'running'
    service.ap.alert_service.observe_recovery.assert_called_once()

    client.on_reconnecting()
    assert await status() == 'retrying'
    client.on_reconnected()
    assert await status() == 'running'
    assert service.ap.alert_service.observe_failure.call_count == 2
    assert service.ap.alert_service.observe_recovery.call_count == 2


@pytest.mark.parametrize('patch', [{'enable': True}, {'adapter': 'probe'}, {'adapter_config': {'token': 'other'}}])
async def test_foreign_workspace_cannot_edit_or_start_saved_bot(service, patch):
    bot_id = await create(service)
    with pytest.raises(WorkspaceNotFoundError):
        await service.update_bot(OTHER, bot_id, patch)

    assert await service.get_bot(OTHER, bot_id, include_secret=True) is None
    assert await service.get_bots(OTHER, include_secret=True) == []
    assert service.ap.platform_mgr.bots == []
    saved = await service.get_bot(OWNER, bot_id, include_secret=True)
    assert saved['enable'] is False
    assert saved['adapter_config'] == {'auth': {'token': 'test-value'}}
    assert 'adapter_config' not in await service.get_bot(OWNER, bot_id)
    assert 'adapter_config' not in (await service.get_bots(OWNER))[0]


async def test_apply_missing_bot_reports_not_found_before_runtime_removal(service):
    bot_id = await create(service)
    service.ap.platform_mgr.remove_bot = AsyncMock()
    with pytest.raises(WorkspaceNotFoundError):
        await service._apply_bot_configuration(OTHER, bot_id)
    service.ap.platform_mgr.remove_bot.assert_not_awaited()


async def test_delete_before_create_reread_reports_not_found(service, monkeypatch):
    get_bot = service.get_bot

    async def delete_before_read(context, bot_uuid, include_secret=False):
        await service.delete_bot(context, bot_uuid)
        return await get_bot(context, bot_uuid, include_secret)

    monkeypatch.setattr(service, 'get_bot', delete_before_read)
    with pytest.raises(WorkspaceNotFoundError):
        await create(service, enabled=True)
    assert await service.get_bots(OWNER) == []
    assert service.ap.task_mgr.tasks == []


async def test_reconfiguration_resets_only_sessions_owned_by_bot_and_workspace(service):
    bot_id = await create(service)
    conversation = SimpleNamespace(bot_uuid=bot_id)
    owned = SimpleNamespace(workspace_uuid=OWNER.workspace_uuid, using_conversation=conversation)
    foreign = SimpleNamespace(workspace_uuid=OTHER.workspace_uuid, using_conversation=conversation)
    legacy = SimpleNamespace(using_conversation=conversation)
    untouched = SimpleNamespace(bot_uuid='another-bot')
    another = SimpleNamespace(workspace_uuid=OWNER.workspace_uuid, using_conversation=untouched)
    service.ap.sess_mgr.session_list = [owned, foreign, legacy, another]

    await service.update_bot(OWNER, bot_id, {'enable': False})

    assert owned.using_conversation is None
    assert foreign.using_conversation is conversation
    assert legacy.using_conversation is conversation
    assert another.using_conversation is untouched


async def test_shutdown_cancels_active_task_and_rejects_late_starts(service):
    started = asyncio.Event()
    stopping = asyncio.Event()
    finish_kill = asyncio.Event()

    async def listen():
        started.set()
        await asyncio.Event().wait()

    async def kill():
        stopping.set()
        await finish_kill.wait()

    adapter = ProbeAdapter({}, None)
    adapter.run_async.side_effect = listen
    adapter.kill.side_effect = kill
    service.ap.platform_mgr.adapter_dict['probe'] = lambda *_args: adapter
    bot_id = await create(service, enabled=True)
    runtime = await service.ap.platform_mgr.get_bot_by_uuid(OWNER, bot_id)
    task = runtime.task_wrapper.task
    await asyncio.wait_for(started.wait(), timeout=5)
    shutdown = asyncio.create_task(runtime.shutdown())
    try:
        await asyncio.wait_for(stopping.wait(), timeout=5)
        assert await service.ap.platform_mgr.resolve_public_bot(bot_id) is None
        await runtime.run()
    finally:
        finish_kill.set()
        await shutdown
    await runtime.run()

    assert task.cancelled()
    assert runtime.task_context.current_action == 'Exited.'
    assert len(service.ap.task_mgr.tasks) == 1
    assert runtime.task_wrapper is None
    runtime.adapter.kill.assert_awaited_once_with()
    service.ap.alert_service.observe_failure.assert_not_called()


async def test_failed_stop_can_be_retried_without_starting_another_listener(service):
    bot_id = await create(service, enabled=True)
    runtime = await service.ap.platform_mgr.get_bot_by_uuid(OWNER, bot_id)
    await runtime.task_wrapper.task
    runtime.adapter.kill.side_effect = [RuntimeError('stop failed'), True]
    with pytest.raises(BotApplyError, match='stop failed'):
        await service.update_bot(OWNER, bot_id, {'enable': False})
    assert await service.ap.platform_mgr.resolve_public_bot(bot_id) is None
    await runtime.run()
    assert runtime.task_wrapper is None
    await service.update_bot(OWNER, bot_id, {'enable': False})
    assert await service.ap.platform_mgr.get_bot_by_uuid(OWNER, bot_id) is None
    assert runtime.adapter.kill.await_count == 2
    runtime.adapter.run_async.assert_awaited_once_with()


async def test_runtime_failure_redacts_configured_token_from_logs_and_alerts(service):
    config = {'auth': {'token': 'test-value'}, 'encrypt-key': 'test-lark-key', 'EncodingAESKey': 'test-aes-key'}
    adapter = ProbeAdapter(config, None)
    adapter.run_async.side_effect = AdapterConfigurationError(
        'connection refused for test-value / test-lark-key / test-aes-key'
    )
    service.ap.platform_mgr.adapter_dict['probe'] = lambda *_args: adapter
    bot_id = await create(service, enabled=True, config=config)
    runtime = await service.ap.platform_mgr.get_bot_by_uuid(OWNER, bot_id)
    await runtime.task_wrapper.task

    logs, count = await service.list_event_logs(OWNER, bot_id, -1, 10)
    assert count == 1
    assert 'connection refused for *** / *** / ***' in logs[0]['text']
    for secret in ('test-value', 'test-lark-key', 'test-aes-key'):
        assert secret not in logs[0]['text']
    assert runtime.task_context.current_action == 'Exited with error.'
    service.ap.alert_service.observe_failure.assert_called_once_with(
        OWNER.workspace_uuid,
        'bot_offline',
        bot_id,
        'Probe',
        error_type='AdapterConfigurationError',
        error_message='connection refused for *** / *** / ***',
    )


@pytest.mark.parametrize('disable', [False, True])
async def test_pool_timeout_restarts_unless_disabled(service, disable):
    adapters = []

    def factory(config, logger):
        adapter = ProbeAdapter(config, logger)
        if not adapters:
            adapter.run_async.side_effect = PoolTimeout('QueuePool checkout timed out')
        adapters.append(adapter)
        return adapter

    service.ap.platform_mgr.adapter_dict['probe'] = factory
    bot_id = await create(service, enabled=True)
    runtime = await service.ap.platform_mgr.get_bot_by_uuid(OWNER, bot_id)
    task = runtime.task_wrapper.task
    async with asyncio.timeout(1):
        while runtime.adapter_status != 'retrying':
            await asyncio.sleep(0)
    service.ap.alert_service.observe_recovery.assert_not_called()
    await runtime.run()
    if disable:
        await asyncio.wait_for(service.update_bot(OWNER, bot_id, {'enable': False}), 1)
        assert task.cancelled() and len(adapters) == 1
    else:
        await asyncio.wait_for(task, 7)
        assert runtime.adapter_status == 'running'
        assert runtime.last_adapter_error == 'TimeoutError: QueuePool checkout timed out'
        assert len(adapters) == 2
        adapters[1].run_async.assert_awaited_once()
        service.ap.alert_service.observe_recovery.assert_called_once()
        logs, _ = await service.list_event_logs(OWNER, bot_id, -1, 10)
        assert any('Retrying platform adapter' in entry['text'] for entry in logs)
        assert any('Platform adapter recovered' in entry['text'] for entry in logs)
    adapters[0].kill.assert_awaited_once()


@pytest.mark.parametrize('cleanup_fails', [False, True])
async def test_partial_listener_registration_cleans_only_candidate_and_preserves_error(service, cleanup_fails):
    bot_id = await create(service, enabled=True)
    manager = service.ap.platform_mgr
    original = await manager.get_bot_by_uuid(OWNER, bot_id)
    await original.task_wrapper.task
    candidate = ProbeAdapter({}, None)
    register = candidate.register_listener

    def register_one(event_type, listener):
        if candidate.listeners:
            raise ValueError('registration failed')
        register(event_type, listener)

    candidate.register_listener = register_one
    if cleanup_fails:
        candidate.kill.side_effect = RuntimeError('cleanup failed')
    manager.adapter_dict['probe'] = lambda *_args: candidate
    saved = await service.get_bot(OWNER, bot_id, include_secret=True)
    with pytest.raises(ValueError, match='registration failed'):
        await manager.load_bot(OWNER, saved)

    assert await manager.get_bot_by_uuid(OWNER, bot_id) is original
    original.adapter.kill.assert_not_awaited()
    candidate.kill.assert_awaited_once()
    if not cleanup_fails:
        assert not candidate.listeners


async def test_startup_load_error_redacts_bot_credentials(service):
    bot_id = await create(service, enabled=True)
    manager = service.ap.platform_mgr
    manager.adapter_dict['probe'] = Mock(side_effect=ValueError('invalid token test-value'))

    await manager._load_workspace_bots(OWNER.workspace_uuid, _binding=OWNER)

    service.ap.logger.error.assert_called_once_with(f'Failed to load bot {bot_id}: ValueError: invalid token ***')


async def test_lookup_discards_runtime_replaced_during_entitlement_check(service, monkeypatch):
    bot_id = await create(service, enabled=True)
    manager = service.ap.platform_mgr
    saved = await service.get_bot(OWNER, bot_id, include_secret=True)
    original = await manager.get_bot_by_uuid(OWNER, bot_id)
    await original.task_wrapper.task
    check = botmgr.require_workspace_platform

    async def replace(ap, workspace_uuid, adapter):
        monkeypatch.setattr(botmgr, 'require_workspace_platform', check)
        await manager.load_bot(OWNER, saved)

    monkeypatch.setattr(botmgr, 'require_workspace_platform', replace)
    assert await manager.get_bot_by_uuid(OWNER, bot_id) is None
    current = await manager.get_bot_by_uuid(OWNER, bot_id)
    assert current is not None and current is not original
