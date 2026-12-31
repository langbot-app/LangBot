from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.platform import botmgr
from langbot.pkg.platform.botmgr import PlatformManager, RuntimeBot
from langbot.pkg.platform.adapter_names import OMNI_ADAPTER_NAMES
from langbot.pkg.workspace.entities import WorkspaceExecutionBinding
from langbot.pkg.workspace.errors import WorkspaceInvariantError
import langbot_plugin.api.entities.builtin.platform.events as platform_events
from tests.factories import friend_message_event, text_chain


WORKSPACE_A = '00000000-0000-0000-0000-00000000000a'
WORKSPACE_B = '00000000-0000-0000-0000-00000000000b'
BOT_A = '10000000-0000-0000-0000-00000000000a'
BOT_B = '10000000-0000-0000-0000-00000000000b'


def _context(workspace_uuid: str, bot_uuid: str, generation: int = 4) -> ExecutionContext:
    return ExecutionContext(
        instance_uuid='instance',
        workspace_uuid=workspace_uuid,
        placement_generation=generation,
        bot_uuid=bot_uuid,
    )


def _runtime(application, workspace_uuid: str, bot_uuid: str) -> RuntimeBot:
    entity = SimpleNamespace(
        uuid=bot_uuid,
        workspace_uuid=workspace_uuid,
        name='Same Name',
        adapter='aiocqhttp',
        enable=True,
        event_bindings=[],
    )
    return RuntimeBot(
        ap=application,
        bot_entity=entity,
        adapter=SimpleNamespace(),
        logger=SimpleNamespace(),
        execution_context=_context(workspace_uuid, bot_uuid),
    )


class _WorkspaceService:
    async def get_execution_binding(self, workspace_uuid, expected_generation=None):
        if workspace_uuid not in {WORKSPACE_A, WORKSPACE_B} or expected_generation != 4:
            raise ValueError('stale')
        return SimpleNamespace(
            instance_uuid='instance',
            workspace_uuid=workspace_uuid,
            placement_generation=4,
        )


@pytest.fixture
def manager():
    application = SimpleNamespace(workspace_service=_WorkspaceService())
    platform_manager = PlatformManager(application)
    platform_manager.bots = [
        _runtime(application, WORKSPACE_A, BOT_A),
        _runtime(application, WORKSPACE_B, BOT_B),
    ]
    return platform_manager


@pytest.mark.asyncio
async def test_runtime_lookup_cannot_guess_another_workspace_bot(manager):
    assert await manager.get_bot_by_uuid(_context(WORKSPACE_A, BOT_A), BOT_A) is manager.bots[0]
    assert await manager.get_bot_by_uuid(_context(WORKSPACE_B, BOT_A), BOT_A) is None
    assert await manager.get_bot_by_uuid(_context(WORKSPACE_A, BOT_B), BOT_B) is None


@pytest.mark.asyncio
async def test_public_route_key_resolves_bound_runtime_and_rejects_non_opaque_input(manager):
    assert await manager.resolve_public_bot(BOT_A) is manager.bots[0]
    assert await manager.resolve_public_bot('Same Name') is None
    assert await manager.resolve_public_bot('not-a-uuid') is None


@pytest.mark.asyncio
async def test_stale_runtime_generation_is_not_returned(manager):
    with pytest.raises(ValueError, match='stale'):
        await manager.get_bot_by_uuid(_context(WORKSPACE_A, BOT_A, generation=5), BOT_A)


@pytest.mark.asyncio
async def test_generation_advance_shuts_down_and_prunes_old_workspace_bots():
    class NoGlobalIterationDict(dict):
        def __iter__(self):
            raise AssertionError('generation advance scanned every bot runtime')

        def items(self):
            raise AssertionError('generation advance scanned every bot runtime')

        def values(self):
            raise AssertionError('generation advance scanned every bot runtime')

    manager = PlatformManager(SimpleNamespace())
    old_bot = SimpleNamespace(
        workspace_uuid=WORKSPACE_A,
        placement_generation=4,
        enable=True,
        shutdown=AsyncMock(),
    )
    other_bot = SimpleNamespace(
        workspace_uuid=WORKSPACE_B,
        placement_generation=4,
        enable=True,
        shutdown=AsyncMock(),
    )
    unrelated_bots = [
        SimpleNamespace(
            workspace_uuid=f'workspace-{index}',
            placement_generation=4,
            enable=False,
            shutdown=AsyncMock(),
        )
        for index in range(1_000)
    ]
    manager.bots = [old_bot, other_bot, *unrelated_bots]
    old_context = _context(WORKSPACE_A, BOT_A, generation=4)
    next_context = _context(WORKSPACE_A, BOT_A, generation=5)

    await manager._observe_execution_context(old_context)
    manager._bots_by_key = NoGlobalIterationDict(manager._bots_by_key)
    await manager._observe_execution_context(next_context)
    manager._bots_by_key = dict(manager._bots_by_key)

    old_bot.shutdown.assert_awaited_once_with()
    assert manager.bots == [other_bot, *unrelated_bots]
    with pytest.raises(WorkspaceInvariantError, match='rolled back'):
        await manager._observe_execution_context(old_context)


@pytest.mark.asyncio
@pytest.mark.parametrize('lazy', [False, True])
async def test_concurrent_websocket_proxy_creation_reuses_one_runtime(lazy):
    created_adapters = []

    class WebsocketAdapter:
        def __init__(self, *_args, **_kwargs):
            created_adapters.append(self)

        def register_listener(self, *_args):
            pass

    application = SimpleNamespace(workspace_service=_WorkspaceService())
    manager = PlatformManager(application)
    loader = Mock(return_value=WebsocketAdapter)
    if lazy:
        manager.adapter_components = [
            SimpleNamespace(metadata=SimpleNamespace(name='websocket'), get_python_component_class=loader)
        ]
    else:
        manager.adapter_dict = {'websocket': WebsocketAdapter}
    context = ExecutionContext(
        instance_uuid='instance',
        workspace_uuid=WORKSPACE_A,
        placement_generation=4,
    )

    runtimes = await asyncio.gather(*(manager.get_websocket_proxy_bot(context) for _ in range(20)))

    assert len(created_adapters) == 1
    assert len({id(runtime) for runtime in runtimes}) == 1
    assert manager.websocket_proxy_bots == {WORKSPACE_A: runtimes[0]}
    assert loader.call_count == int(lazy)
    assert manager.has_websocket_proxy_bot(WORKSPACE_A) is True
    assert manager.has_websocket_proxy_bot(WORKSPACE_B) is False
    assert runtimes[0].bot_entity.uuid == 'websocket-proxy-bot'


@pytest.mark.asyncio
async def test_websocket_proxy_cache_evicts_oldest_idle_workspace():
    created_adapters = []

    class WebsocketAdapter:
        def __init__(self, *_args, **_kwargs):
            self.kill = AsyncMock()
            self.inbound_listener_tasks = set()
            created_adapters.append(self)

        def register_listener(self, *_args):
            pass

    application = SimpleNamespace(
        workspace_service=_WorkspaceService(),
        instance_config=SimpleNamespace(
            data={
                'system': {
                    'websocket_retention': {'max_workspace_proxies': 1},
                }
            }
        ),
    )
    manager = PlatformManager(application)
    manager.adapter_dict = {'websocket': WebsocketAdapter}

    await manager.get_websocket_proxy_bot(
        ExecutionContext(
            instance_uuid='instance',
            workspace_uuid=WORKSPACE_A,
            placement_generation=4,
        )
    )
    second = await manager.get_websocket_proxy_bot(
        ExecutionContext(
            instance_uuid='instance',
            workspace_uuid=WORKSPACE_B,
            placement_generation=4,
        )
    )

    created_adapters[0].kill.assert_awaited_once_with()
    assert manager.websocket_proxy_bots == {WORKSPACE_B: second}
    assert WORKSPACE_A not in manager._proxy_last_accessed
    # Plugin bot guards rely on this: an evicted proxy is no longer addressable.
    assert manager.has_websocket_proxy_bot(WORKSPACE_B) is True
    assert manager.has_websocket_proxy_bot(WORKSPACE_A) is False


@pytest.mark.asyncio
async def test_reload_stops_and_drops_existing_platform_runtimes():
    old_bot = SimpleNamespace(enable=True, shutdown=AsyncMock())
    old_proxy = SimpleNamespace(enable=True, shutdown=AsyncMock())
    persistence_mgr = SimpleNamespace(
        execute_async=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
    )
    application = SimpleNamespace(
        logger=SimpleNamespace(info=lambda *_args: None, warning=lambda *_args: None),
        persistence_mgr=persistence_mgr,
        workspace_service=SimpleNamespace(),
    )
    manager = PlatformManager(application)
    manager.bots = [old_bot]
    manager.websocket_proxy_bots = {WORKSPACE_A: old_proxy}
    manager._scope_generations = {('instance', WORKSPACE_A): 4}

    await manager.load_bots_from_db()

    old_bot.shutdown.assert_awaited_once_with()
    old_proxy.shutdown.assert_awaited_once_with()
    assert manager.bots == []
    assert manager.websocket_proxy_bots == {}
    assert manager._scope_generations == {}


@pytest.mark.asyncio
@pytest.mark.parametrize('lazy', [False, True])
@pytest.mark.parametrize(
    ('saved_adapter', 'registered_adapter'),
    [('probe', 'probe'), ('aiocqhttp-eba', 'onebot-v11'), ('aiocqhttp-omni', 'onebot-v11')]
    + [(f'{name}-eba', f'{name}-omni') for name in sorted(OMNI_ADAPTER_NAMES)],
)
async def test_cloud_startup_reuses_validated_platform_binding(saved_adapter, registered_adapter, lazy):
    class TenantUow:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class ProbeAdapter:
        def __init__(self, _config, _logger):
            self.listeners = []

        def register_listener(self, event_type, listener):
            self.listeners.append((event_type, listener))

        async def kill(self):
            return None

    binding = WorkspaceExecutionBinding(
        instance_uuid='instance',
        workspace_uuid=WORKSPACE_A,
        placement_generation=4,
        write_fenced=False,
        state='active',
    )
    bot = Bot(
        uuid=BOT_A,
        workspace_uuid=WORKSPACE_A,
        name='Probe',
        description='',
        adapter=saved_adapter,
        adapter_config={},
        enable=True,
        event_bindings=[],
    )
    workspace_service = SimpleNamespace(
        list_active_execution_bindings=AsyncMock(return_value=[binding]),
        get_execution_binding=AsyncMock(
            side_effect=AssertionError('startup platform loader repeated a validated binding lookup')
        ),
    )
    application = SimpleNamespace(
        logger=SimpleNamespace(
            info=lambda *_args, **_kwargs: None,
            warning=lambda *_args, **_kwargs: None,
            error=lambda *_args, **_kwargs: None,
        ),
        persistence_mgr=SimpleNamespace(
            mode=SimpleNamespace(value='cloud_runtime'),
            tenant_uow=lambda _workspace_uuid: TenantUow(),
            execute_async=AsyncMock(return_value=SimpleNamespace(all=lambda: [bot])),
        ),
        workspace_service=workspace_service,
    )
    manager = PlatformManager(application)
    loader = Mock(return_value=ProbeAdapter)
    if lazy:
        manager.adapter_components = [
            SimpleNamespace(metadata=SimpleNamespace(name=registered_adapter), get_python_component_class=loader)
        ]
    else:
        manager.adapter_dict = {registered_adapter: ProbeAdapter}

    await manager.load_bots_from_db()

    assert len(manager.bots) == 1
    assert manager.bots[0].bot_entity.adapter == registered_adapter
    workspace_service.get_execution_binding.assert_not_awaited()
    assert loader.call_count == int(lazy)


@pytest.mark.asyncio
async def test_runtime_bot_revalidates_its_generation_before_handling_events(manager):
    runtime_bot = manager.bots[0]

    await runtime_bot.assert_execution_active()

    runtime_bot.placement_generation = 5
    with pytest.raises(ValueError, match='stale'):
        await runtime_bot.assert_execution_active()


def test_runtime_bot_rejects_workspace_mismatch():
    application = SimpleNamespace()
    entity = SimpleNamespace(
        uuid=BOT_A,
        workspace_uuid=WORKSPACE_A,
        name='Bot',
        adapter='aiocqhttp',
        enable=True,
        event_bindings=[],
    )
    with pytest.raises(WorkspaceRequiredError):
        RuntimeBot(
            ap=application,
            bot_entity=entity,
            adapter=SimpleNamespace(),
            logger=SimpleNamespace(),
            execution_context=_context(WORKSPACE_B, BOT_A),
        )


class _ScopeOnlyPersistenceManager:
    mode = SimpleNamespace(value='cloud_runtime')

    def __init__(self):
        self.active_workspace = None

    @contextlib.asynccontextmanager
    async def tenant_scope(self, workspace_uuid: str):
        assert self.active_workspace is None
        self.active_workspace = workspace_uuid
        try:
            yield
        finally:
            self.active_workspace = None

    def current_session(self):
        return None


class _ListenerAdapter:
    def __init__(self):
        self.listeners = {}

    def register_listener(self, event_type, listener):
        self.listeners[event_type] = listener


@pytest.mark.asyncio
async def test_platform_callback_carries_scope_without_holding_database_session():
    persistence_mgr = _ScopeOnlyPersistenceManager()
    adapter = _ListenerAdapter()

    async def push_person_message(*_args, **_kwargs):
        assert persistence_mgr.active_workspace == WORKSPACE_A
        assert persistence_mgr.current_session() is None
        return True

    application = SimpleNamespace(
        persistence_mgr=persistence_mgr,
        workspace_service=_WorkspaceService(),
        webhook_pusher=SimpleNamespace(push_person_message=push_person_message),
    )
    entity = SimpleNamespace(
        uuid=BOT_A,
        workspace_uuid=WORKSPACE_A,
        name='Bot',
        adapter='aiocqhttp',
        enable=True,
        event_bindings=[],
    )
    logger = SimpleNamespace(debug=AsyncMock(), info=AsyncMock(), error=AsyncMock())
    runtime = RuntimeBot(
        ap=application,
        bot_entity=entity,
        adapter=adapter,
        logger=logger,
        execution_context=_context(WORKSPACE_A, BOT_A),
    )
    await runtime.initialize()

    listener = adapter.listeners[platform_events.FriendMessage]
    event = friend_message_event(text_chain('hello'), sender_id='user')
    runtime._begin_message = AsyncMock(return_value=(None, False))
    await listener(event, adapter)

    assert persistence_mgr.active_workspace is None
    logger.debug.assert_awaited()


@pytest.mark.asyncio
async def test_load_bot_ignores_fields_derived_by_the_bot_service():
    class ProbeAdapter:
        def __init__(self, _config, _logger):
            pass

        def register_listener(self, *_args):
            pass

        async def kill(self):
            return None

    application = SimpleNamespace(logger=Mock(), workspace_service=_WorkspaceService())
    platform_manager = PlatformManager(application)
    platform_manager.adapter_dict = {'probe': ProbeAdapter}

    runtime_bot = await platform_manager.load_bot(
        _context(WORKSPACE_A, BOT_A),
        {
            'uuid': BOT_A,
            'workspace_uuid': WORKSPACE_A,
            'name': 'Probe',
            'description': '',
            'adapter': 'probe',
            'adapter_config': {},
            'enable': True,
            'event_bindings': [],
            # BotService.get_bot adds this for adapters with a native command menu.
            'platform_command_registration': {'commands': []},
        },
    )

    assert platform_manager.bots == [runtime_bot]


@pytest.mark.asyncio
async def test_cloud_launch_bounds_handshakes_and_skips_a_stalled_bot():
    ap = SimpleNamespace(deployment=SimpleNamespace(mode='cloud'))
    ap.platform_mgr = PlatformManager(ap)
    ap.platform_mgr.handshake_slots = asyncio.Semaphore(2)
    started = []
    active = set()
    other_bots_ready = asyncio.Event()
    stalled = asyncio.Event()

    async def start(index):
        bot = _runtime(ap, WORKSPACE_A, BOT_A)
        bot.assert_execution_active = AsyncMock()

        async def connect():
            bot.assert_execution_active.assert_awaited_once()
            started.append(index)
            active.add(index)
            try:
                assert len(active) <= 2
                if index == 0:
                    await stalled.wait()
                else:
                    await asyncio.sleep(0)
            finally:
                active.remove(index)

        bot.adapter = SimpleNamespace(startup_returns_when_connected=True, run_async=connect)
        async with bot._adapter_listener() as listener:
            await listener
            if index == 5:
                other_bots_ready.set()

    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        for index in range(6):
            group.create_task(start(index))
        await other_bots_ready.wait()
        assert started == list(range(6)) and active == {0}
        stalled.set()
    assert not active


@pytest.mark.asyncio
async def test_cloud_stalled_handshakes_release_every_slot_before_they_time_out(monkeypatch):
    monkeypatch.setattr(botmgr, '_HANDSHAKE_SLOT_SECONDS', 0.01)
    monkeypatch.setattr(botmgr, '_HANDSHAKE_TIMEOUT_SECONDS', 0.2)
    ap = SimpleNamespace(deployment=SimpleNamespace(mode='cloud'))
    ap.platform_mgr = PlatformManager(ap)
    ap.platform_mgr.handshake_slots = asyncio.Semaphore(2)
    order = []

    async def start(name, run_async):
        bot = _runtime(ap, WORKSPACE_A, BOT_A)
        bot.assert_execution_active = AsyncMock()
        bot.adapter = SimpleNamespace(startup_returns_when_connected=True, run_async=run_async)
        try:
            async with bot._adapter_listener():
                order.append(name)
        except TimeoutError:
            order.append(f'{name} timed out')

    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        for index in range(4):
            group.create_task(start(f'stalled-{index}', asyncio.Event().wait))
        group.create_task(start('healthy', AsyncMock()))

    assert order[0] == 'healthy'
    assert sorted(order[1:]) == [f'stalled-{index} timed out' for index in range(4)]


@pytest.mark.asyncio
async def test_cloud_stalled_handshakes_cannot_queue_lifetime_listeners(monkeypatch):
    # Freeze the whole first wave until the other adapters have started.
    monkeypatch.setattr(botmgr, '_HANDSHAKE_SLOT_SECONDS', 30)
    ap = SimpleNamespace(deployment=SimpleNamespace(mode='cloud'), workspace_service=_WorkspaceService())
    ap.entitlement_resolver = SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(features={})))
    ap.platform_mgr = PlatformManager(ap)
    release = asyncio.Event()
    started = 0

    async def stalled():
        nonlocal started
        started += 1
        await release.wait()

    async def idle():
        await asyncio.sleep(0)

    async def launch(handshake):
        bot = _runtime(ap, WORKSPACE_A, BOT_A)
        bot.adapter = SimpleNamespace(
            startup_returns_when_connected=handshake, run_async=stalled if handshake else idle
        )
        async with bot._adapter_listener() as listener:
            await listener

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        for _ in range(217):
            group.create_task(launch(True))
        await asyncio.gather(*(launch(False) for _ in range(800)))
        assert started == 8
        release.set()
    assert started == 217


@pytest.mark.asyncio
async def test_cloud_listener_releases_slot_before_shutdown_and_rechecks_queued_placement():
    ap = SimpleNamespace(deployment=SimpleNamespace(mode='cloud'))
    ap.platform_mgr = PlatformManager(ap)
    ap.platform_mgr.connection_slots = asyncio.Semaphore(1)
    bot = _runtime(ap, WORKSPACE_A, BOT_A)
    bot.assert_execution_active = AsyncMock()
    bot.adapter.run_async = asyncio.Event().wait
    queued = _runtime(ap, WORKSPACE_B, BOT_B)
    queued.assert_execution_active = AsyncMock(side_effect=WorkspaceInvariantError('fenced'))
    queued.adapter.run_async = AsyncMock()

    async with asyncio.timeout(2):
        async with bot._adapter_listener() as listener:
            assert not listener.done()
            with pytest.raises(WorkspaceInvariantError, match='fenced'):
                async with queued._adapter_listener():
                    pytest.fail('fenced bot started')
            queued.adapter.run_async.assert_not_awaited()
        assert listener.cancelled()
