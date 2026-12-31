import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service import bot as bot_service
from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.api.http.service.bot_errors import BotApplyError
from langbot.pkg.core.taskmgr import AsyncTaskManager
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.errors.platform import AdapterConfigurationError
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.platform import botmgr
from langbot.pkg.platform.command_registration import TELEGRAM_COMMANDS
from langbot.pkg.utils.bounded_executor import BoundedThreadPoolExecutor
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
            await conn.run_sync(LegacyPipeline.__table__.create)
            await conn.execute(
                LegacyPipeline.__table__.insert().values(
                    uuid='default',
                    workspace_uuid=OWNER.workspace_uuid,
                    name='Default',
                    description='',
                    stages=[],
                    config={},
                    for_version='4.11',
                )
            )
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


def import_held_until_finish(service, adapter):
    """Make ``adapter`` cold; its import starts by setting the event and waits for ``finish``.

    Other cold adapters stay available.
    """
    loop = asyncio.get_running_loop()
    importing = asyncio.Event()
    finish = threading.Event()

    def load():
        loop.call_soon_threadsafe(importing.set)
        assert finish.wait(5), 'the import blocked the event loop'
        return ProbeAdapter

    manager = service.ap.platform_mgr
    manager.adapter_dict.pop(adapter, None)
    manager.adapter_components = [
        *manager.adapter_components,
        SimpleNamespace(metadata=SimpleNamespace(name=adapter), get_python_component_class=load),
    ]
    return importing, finish


async def until_saved(service, bot_uuid, reached):
    """Wait until a change is in the database; applying it may still wait for an import."""
    async with asyncio.timeout(5):
        while not reached(await service.get_bot(OWNER, bot_uuid, include_secret=True)):
            await asyncio.sleep(0.01)


def observe_import_waiters(manager, monkeypatch, adapter, count):
    """Signal when distinct starts have reached the import, without polling or sleeping."""
    prepare = manager.prepare_adapter
    waiting = asyncio.Event()
    waiters = set()

    async def observe(name):
        if name == adapter:
            waiters.add(asyncio.current_task())
            if len(waiters) == count:
                waiting.set()
        return await prepare(name)

    monkeypatch.setattr(manager, 'prepare_adapter', observe)
    return waiting


async def test_saved_bot_starts_when_its_client_leaves_during_the_first_sdk_import(service, monkeypatch):
    manager = service.ap.platform_mgr
    importing, finish = import_held_until_finish(service, 'probe')
    component = manager.get_available_adapter_manifest_by_name('probe')
    load = Mock(wraps=component.get_python_component_class)
    component.get_python_component_class = load
    creating = asyncio.create_task(create(service, enabled=True))
    await asyncio.wait_for(importing.wait(), timeout=5)
    recovery = observe_import_waiters(manager, monkeypatch, 'probe', 1)
    try:
        creating.cancel()
        with pytest.raises(asyncio.CancelledError):
            await creating
        await asyncio.wait_for(recovery.wait(), timeout=3)
    finally:
        finish.set()
    await service.ap.task_mgr.wait_all()

    (saved,) = await service.get_bots(OWNER)
    runtime = await manager.get_bot_by_uuid(OWNER, saved['uuid'])
    runtime.adapter.run_async.assert_awaited_once_with()
    load.assert_called_once_with()


@pytest.mark.parametrize('change', ['delete', 'disable'])
async def test_removed_bot_stops_when_its_client_leaves_while_the_adapter_is_stopping(service, change):
    manager = service.ap.platform_mgr
    bot_uuid = await create(service, enabled=True)
    runtime = await manager.get_bot_by_uuid(OWNER, bot_uuid)
    stopping = asyncio.Event()

    async def hang_once():
        runtime.adapter.kill.side_effect = None
        stopping.set()
        await asyncio.Event().wait()

    runtime.adapter.kill.side_effect = hang_once
    if change == 'delete':
        removing = asyncio.create_task(service.delete_bot(OWNER, bot_uuid))
    else:
        removing = asyncio.create_task(service.update_bot(OWNER, bot_uuid, {'enable': False}))
    await asyncio.wait_for(stopping.wait(), timeout=5)
    removing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await removing
    await service.ap.task_mgr.wait_all()

    assert await manager.get_bot_by_uuid(OWNER, bot_uuid) is None
    assert runtime.adapter.kill.await_count == 2


async def test_other_bots_can_be_changed_during_an_import(service):
    manager = service.ap.platform_mgr
    first, second = await create(service, enabled=True), await create(service)
    importing, finish = import_held_until_finish(service, 'cold')
    creating = asyncio.create_task(
        service.create_bot(OWNER, {'adapter': 'cold', 'name': 'Cold', 'adapter_config': {}, 'enable': True})
    )
    await asyncio.wait_for(importing.wait(), timeout=5)
    try:
        async with asyncio.timeout(3):
            await service.delete_bot(OWNER, first)
            await service.update_bot(OWNER, second, {'enable': True})
            await service.update_bot(OWNER, second, {'name': 'New name'})
            assert await manager.get_bot_by_uuid(OWNER, first) is None
            runtime = await manager.get_bot_by_uuid(OWNER, second)
    finally:
        finish.set()
        await creating
    assert runtime.bot_entity.name == 'New name'
    runtime.adapter.run_async.assert_awaited_once_with()


@pytest.mark.parametrize('change', ['delete', 'disable', 'edit', 'adapter'])
async def test_change_saved_after_a_start_read_the_bot_wins(service, monkeypatch, change):
    manager = service.ap.platform_mgr
    manager.adapter_dict['other'] = type('OtherAdapter', (ProbeAdapter,), {})
    # Reading a Bot whose adapter has a native command menu also looks up the language.
    monkeypatch.setattr(
        ProbeAdapter, 'command_registration_capability', staticmethod(lambda: TELEGRAM_COMMANDS), raising=False
    )
    bot_uuid = await create(service)
    importing, finish = import_held_until_finish(service, 'probe')
    has_read, resume = asyncio.Event(), asyncio.Event()

    async def language(_ap, _workspace_uuid):
        if asyncio.current_task() is enabling:
            has_read.set()
            await resume.wait()
        return 'en_US'

    monkeypatch.setattr(bot_service, 'get_workspace_language', language)
    enabling = asyncio.create_task(service.update_bot(OWNER, bot_uuid, {'enable': True}))
    await asyncio.wait_for(importing.wait(), timeout=5)
    finish.set()
    await asyncio.wait_for(has_read.wait(), timeout=5)
    policy = {'output': {'misc': {'quote-origin': True}}}
    if change == 'delete':
        await service.delete_bot(OWNER, bot_uuid)
    elif change == 'disable':
        await service.update_bot(OWNER, bot_uuid, {'enable': False})
    elif change == 'edit':
        await service.update_bot(OWNER, bot_uuid, {'name': 'New name', 'message_policy': policy})
    else:
        await service.update_bot(OWNER, bot_uuid, {'adapter': 'other'})
    resume.set()
    await enabling

    runtime = await manager.get_bot_by_uuid(OWNER, bot_uuid)
    if change in ('delete', 'disable'):
        assert runtime is None
        return
    saved = await service.get_bot(OWNER, bot_uuid)
    assert (runtime.bot_entity.name, runtime.bot_entity.message_policy) == (saved['name'], saved['message_policy'])
    assert type(runtime.adapter) is manager.adapter_dict[saved['adapter']]
    runtime.adapter.run_async.assert_awaited_once_with()


async def test_shutdown_during_a_first_import_leaves_no_bot_running(service):
    manager = service.ap.platform_mgr
    bot_uuid = await create(service)
    importing, finish = import_held_until_finish(service, 'probe')
    enabling = asyncio.create_task(service.update_bot(OWNER, bot_uuid, {'enable': True}))
    await asyncio.wait_for(importing.wait(), timeout=5)
    try:
        await asyncio.wait_for(manager.shutdown(), timeout=3)
    finally:
        finish.set()
    await enabling

    assert manager.bots == []
    assert (await service.get_bot(OWNER, bot_uuid))['enable'] is True


async def test_bot_does_not_start_when_the_shutdown_begins_during_its_load(service, monkeypatch):
    manager = service.ap.platform_mgr
    bot_uuid = await create(service)
    loading, resume, loaded = asyncio.Event(), asyncio.Event(), []
    initialize = botmgr.RuntimeBot.initialize

    async def slow_kill():
        await asyncio.sleep(0.01)

    async def held_initialize(runtime):
        runtime.adapter.kill.side_effect = slow_kill
        loaded.append(runtime)
        loading.set()
        await resume.wait()
        await initialize(runtime)

    monkeypatch.setattr(botmgr.RuntimeBot, 'initialize', held_initialize)
    enabling = asyncio.create_task(service.update_bot(OWNER, bot_uuid, {'enable': True}))
    await asyncio.wait_for(loading.wait(), timeout=5)
    stopping = asyncio.create_task(manager.shutdown())
    await asyncio.sleep(0)
    resume.set()
    await asyncio.gather(enabling, stopping)

    (runtime,) = loaded
    runtime.adapter.run_async.assert_not_called()
    runtime.adapter.kill.assert_awaited_once_with()
    assert manager.bots == []


@pytest.mark.parametrize('queue_full', [False, True], ids=['workers_busy', 'queue_full'])
async def test_cold_adapter_does_not_compete_with_default_executor_jobs(service, queue_full):
    manager = service.ap.platform_mgr
    load = Mock(return_value=ProbeAdapter)
    manager.adapter_components = [
        SimpleNamespace(metadata=SimpleNamespace(name='cold'), get_python_component_class=load)
    ]
    executor = BoundedThreadPoolExecutor(max_workers=2, max_pending=1)
    asyncio.get_running_loop().set_default_executor(executor)
    finish = threading.Event()
    slots = executor.max_workers + int(queue_full)
    jobs = asyncio.gather(*(asyncio.to_thread(finish.wait, 10) for _ in range(slots)))
    try:
        async with asyncio.timeout(5):
            while executor.snapshot()['running'] < executor.max_workers or executor.snapshot()['inflight'] < slots:
                await asyncio.sleep(0.001)
            bot_id = await service.create_bot(
                OWNER, {'name': 'Cold', 'adapter': 'cold', 'adapter_config': {}, 'enable': True}
            )
            runtime = await manager.get_bot_by_uuid(OWNER, bot_id)
            await runtime.task_wrapper.task
            runtime.adapter.run_async.assert_awaited_once_with()
            load.assert_called_once_with()
            assert executor.snapshot()['submitted_total'] == slots
            assert executor.snapshot()['rejected_total'] == 0
    finally:
        finish.set()
        await jobs


@pytest.mark.parametrize('second_enabled', [False, True])
async def test_waiting_starts_recheck_their_own_bot_before_importing(service, monkeypatch, second_enabled):
    manager = service.ap.platform_mgr
    importing, finish = import_held_until_finish(service, 'busy')
    load = Mock(return_value=ProbeAdapter)
    manager.adapter_components.append(
        SimpleNamespace(metadata=SimpleNamespace(name='shared'), get_python_component_class=load)
    )
    first, second = [
        await service.create_bot(OWNER, {'adapter': 'shared', 'name': name, 'adapter_config': {}, 'enable': False})
        for name in ('First', 'Second')
    ]
    waiting = observe_import_waiters(manager, monkeypatch, 'shared', 2)
    busy = asyncio.create_task(
        service.create_bot(OWNER, {'name': 'Busy', 'adapter': 'busy', 'adapter_config': {}, 'enable': True})
    )
    await asyncio.wait_for(importing.wait(), 5)
    starts = [asyncio.create_task(service.update_bot(OWNER, key, {'enable': True})) for key in (first, second)]
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        await service.update_bot(OWNER, first, {'enable': False})
        if not second_enabled:
            await service.delete_bot(OWNER, second)
        load.assert_not_called()
    finally:
        finish.set()
        await asyncio.gather(busy, *starts)

    assert await manager.get_bot_by_uuid(OWNER, first) is None
    assert (await manager.get_bot_by_uuid(OWNER, second) is not None) == second_enabled
    assert load.call_count == int(second_enabled)


@pytest.mark.parametrize('waits_for', ['import', 'stop'])
async def test_disabled_bot_does_not_import_its_sdk_after_waiting_for_another_bot(service, waits_for):
    manager = service.ap.platform_mgr
    load = Mock(return_value=ProbeAdapter)
    manager.adapter_components = [
        SimpleNamespace(metadata=SimpleNamespace(name='unused'), get_python_component_class=load)
    ]
    bot_uuid = await service.create_bot(
        OWNER, {'adapter': 'unused', 'name': 'Bot', 'adapter_config': {}, 'enable': False}
    )
    if waits_for == 'import':
        waiting, finish = import_held_until_finish(service, 'cold')
        other = asyncio.create_task(
            service.create_bot(OWNER, {'adapter': 'cold', 'name': 'Cold', 'adapter_config': {}, 'enable': True})
        )
    else:
        waiting, finish = asyncio.Event(), asyncio.Event()
        other_uuid = await create(service, enabled=True)

        async def slow_kill():
            waiting.set()
            await finish.wait()

        (await manager.get_bot_by_uuid(OWNER, other_uuid)).adapter.kill.side_effect = slow_kill
        other = asyncio.create_task(service.delete_bot(OWNER, other_uuid))
    await asyncio.wait_for(waiting.wait(), timeout=5)
    enabling = asyncio.create_task(service.update_bot(OWNER, bot_uuid, {'enable': True}))
    await until_saved(service, bot_uuid, lambda bot: bot['enable'])
    await asyncio.sleep(0.05)
    disabling = asyncio.create_task(service.update_bot(OWNER, bot_uuid, {'enable': False}))
    await until_saved(service, bot_uuid, lambda bot: not bot['enable'])
    finish.set()
    await asyncio.gather(other, enabling, disabling)

    load.assert_not_called()
    assert await manager.get_bot_by_uuid(OWNER, bot_uuid) is None


@pytest.mark.parametrize('last', ['delete', 'disable'])
@pytest.mark.parametrize('own_import', [True, False], ids=['own_import', 'other_bots_import'])
async def test_stopped_bot_stays_stopped_when_older_saves_wait_for_an_import(service, own_import, last):
    manager = service.ap.platform_mgr
    if own_import:
        importing, finish = import_held_until_finish(service, 'cold')
        bot_uuid = await service.create_bot(
            OWNER, {'adapter': 'cold', 'name': 'Bot', 'adapter_config': {}, 'enable': False}
        )
        changes = [asyncio.create_task(service.update_bot(OWNER, bot_uuid, {'enable': True}))]
    else:
        bot_uuid = await create(service, enabled=True)
        importing, finish = import_held_until_finish(service, 'cold')
        changes = [
            asyncio.create_task(
                service.create_bot(OWNER, {'adapter': 'cold', 'name': 'Cold', 'adapter_config': {}, 'enable': True})
            )
        ]
    await asyncio.wait_for(importing.wait(), timeout=5)
    changes.append(asyncio.create_task(service.update_bot(OWNER, bot_uuid, {'adapter_config': {'token': 'two'}})))
    await until_saved(service, bot_uuid, lambda bot: bot['adapter_config'] == {'token': 'two'})
    if last == 'delete':
        changes.append(asyncio.create_task(service.delete_bot(OWNER, bot_uuid)))
    else:
        changes.append(asyncio.create_task(service.update_bot(OWNER, bot_uuid, {'enable': False})))
    await until_saved(service, bot_uuid, lambda bot: bot is None or not bot['enable'])
    finish.set()
    await asyncio.gather(*changes)

    assert await manager.get_bot_by_uuid(OWNER, bot_uuid) is None


async def test_change_saved_during_the_first_import_reaches_the_running_bot(service):
    importing, finish = import_held_until_finish(service, 'cold')
    bot_uuid = await service.create_bot(
        OWNER, {'adapter': 'cold', 'name': 'Old name', 'adapter_config': {}, 'enable': False}
    )
    enabling = asyncio.create_task(service.update_bot(OWNER, bot_uuid, {'enable': True}))
    await asyncio.wait_for(importing.wait(), timeout=5)
    renaming = asyncio.create_task(service.update_bot(OWNER, bot_uuid, {'name': 'New name'}))
    await until_saved(service, bot_uuid, lambda bot: bot['name'] == 'New name')
    finish.set()
    await asyncio.gather(enabling, renaming)

    runtime = await service.ap.platform_mgr.get_bot_by_uuid(OWNER, bot_uuid)
    assert runtime.bot_entity.name == 'New name'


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


async def test_unattended_wechat_login_stops_requesting_qr_codes(service, monkeypatch):
    from langbot.libs.openclaw_weixin_api.client import OpenClawWeixinClient
    from langbot.libs.openclaw_weixin_api.types import QRCodeResponse, QRStatusResponse
    from langbot.pkg.platform.sources.openclaw_weixin import OpenClawWeixinAdapter

    fetch = AsyncMock(return_value=QRCodeResponse(qrcode='qr', qrcode_img_content='https://qr.test'))
    monkeypatch.setattr(OpenClawWeixinClient, 'fetch_qrcode', fetch)
    monkeypatch.setattr(OpenClawWeixinClient, '_fetch_qr_image_base64', AsyncMock(return_value=''))
    monkeypatch.setattr(
        OpenClawWeixinClient, 'poll_qrcode_status', AsyncMock(return_value=QRStatusResponse(status='expired'))
    )
    service.ap.platform_mgr.adapter_dict['probe'] = OpenClawWeixinAdapter
    bot_id = await create(service, enabled=True, config={'token': ''})
    runtime = await service.ap.platform_mgr.get_bot_by_uuid(OWNER, bot_id)

    await asyncio.wait_for(asyncio.shield(runtime.task_wrapper.task), timeout=3)

    assert runtime.adapter_status == 'exited_with_error'
    assert 'login was not completed' in runtime.last_adapter_error
    assert fetch.await_count == 5
