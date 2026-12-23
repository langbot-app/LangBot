"""Adapter metadata stays available without importing unused platform SDKs."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.errors.platform import AdapterNotFoundError
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.platform.botmgr import PlatformManager


CONTEXT = ExecutionContext('instance', 'workspace', 1)


class ProbeAdapter:
    def __init__(self, _config, _logger):
        self.kill = AsyncMock(return_value=True)

    def register_listener(self, *_args):
        pass


def component(name, loader):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        get_python_component_class=loader,
        to_plain_dict=lambda: {'name': name},
    )


def bot(adapter):
    return Bot(uuid=adapter, workspace_uuid='workspace', name=adapter, adapter=adapter, adapter_config={}, enable=True)


def manager_with(**loaders):
    manager = PlatformManager(
        SimpleNamespace(
            logger=Mock(),
            task_mgr=Mock(),
            workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=CONTEXT)),
        )
    )
    manager.adapter_components = [component(name, loader) for name, loader in loaders.items()]
    return manager


@pytest.mark.asyncio
@pytest.mark.parametrize('disabled', [False, True])
async def test_initialize_lists_unused_adapters_without_importing_them(disabled):
    loader = Mock(side_effect=ModuleNotFoundError('SDK is not installed'))
    app = SimpleNamespace(
        storage_mgr=SimpleNamespace(storage_provider=SimpleNamespace(delete_dir_recursive=AsyncMock())),
        instance_config=SimpleNamespace(data={'system': {'disabled_adapters': ['lark-eba'] if disabled else []}}),
        discover=SimpleNamespace(get_components_by_kind=lambda _: [component('lark-omni', loader)]),
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(side_effect=ValueError('no workspace'))),
    )
    manager = PlatformManager(app)
    manager.load_bots_from_db = AsyncMock()
    await manager.initialize()
    if disabled:
        assert manager.get_available_adapters_info() == []
        with pytest.raises(AdapterNotFoundError):
            manager._get_adapter_class('lark-eba')
    else:
        assert manager.get_available_adapters_info() == [{'name': 'lark-omni'}]
        assert manager.get_available_adapter_info_by_name('lark-eba') == {'name': 'lark-omni'}
    assert manager.adapter_dict == {}
    loader.assert_not_called()


@pytest.mark.parametrize('name', ['missing', 'lark-eba'])
def test_missing_or_disabled_adapter_cannot_be_loaded(name):
    manager = PlatformManager(SimpleNamespace())
    with pytest.raises(AdapterNotFoundError):
        manager._get_adapter_class(name)
    assert manager.adapter_dict == {}


def test_first_use_normalizes_alias_and_caches_only_successful_import():
    adapter = type('Adapter', (), {})
    loader = Mock(side_effect=[ModuleNotFoundError('missing SDK'), adapter])
    manager = PlatformManager(SimpleNamespace())
    manager.adapter_components = [component('lark-omni', loader)]
    with pytest.raises(ModuleNotFoundError, match='missing SDK'):
        manager._get_adapter_class('lark-eba')
    assert manager.adapter_dict == {}
    assert manager._get_adapter_class('lark-eba') is adapter
    assert manager._get_adapter_class('lark-omni') is adapter
    assert loader.call_count == 2


@pytest.mark.asyncio
async def test_cold_import_keeps_the_loop_and_running_bots_available():
    loop = asyncio.get_running_loop()
    seen = {}

    def load():
        # Some SDKs store the current loop on import and run their tasks on it later.
        seen['loop'] = asyncio.get_event_loop()
        lookup = asyncio.run_coroutine_threadsafe(manager.get_bot_by_uuid(CONTEXT, 'warm'), loop)
        seen['bot'] = lookup.result(timeout=5)
        return ProbeAdapter

    manager = manager_with(warm=lambda: ProbeAdapter, cold=load)
    warm = await manager.load_bot(CONTEXT, bot('warm'))
    cold = await manager.load_bot(CONTEXT, bot('cold'))
    assert seen == {'loop': loop, 'bot': warm}
    assert manager.bots == [warm, cold]


@pytest.mark.asyncio
async def test_shutdown_does_not_wait_for_a_cold_import_and_its_bot_is_not_loaded():
    loop = asyncio.get_running_loop()
    importing = asyncio.Event()
    finish = threading.Event()

    def load():
        loop.call_soon_threadsafe(importing.set)
        assert finish.wait(5), 'the import blocked the event loop'
        return ProbeAdapter

    late = Mock(return_value=ProbeAdapter)
    manager = manager_with(cold=load, late=late)
    loading = asyncio.create_task(manager.load_bot(CONTEXT, bot('cold')))
    await asyncio.wait_for(importing.wait(), 5)
    try:
        await asyncio.wait_for(manager.shutdown(), 3)
        assert await asyncio.wait_for(loading, 3) is None
        assert await manager.load_bot(CONTEXT, bot('late')) is None
    finally:
        finish.set()
    late.assert_not_called()
    assert manager.bots == []


@pytest.mark.asyncio
async def test_failed_import_that_nobody_waits_for_any_more_leaves_no_warning_and_can_be_retried():
    loop = asyncio.get_running_loop()
    importing = asyncio.Event()
    finish = threading.Event()

    def fail_once():
        if finish.is_set():
            return ProbeAdapter
        loop.call_soon_threadsafe(importing.set)
        assert finish.wait(5), 'the import blocked the event loop'
        raise ModuleNotFoundError('missing SDK')

    manager = manager_with(cold=fail_once)
    waiting = asyncio.create_task(manager.prepare_adapter('cold'))
    await asyncio.wait_for(importing.wait(), 5)
    _, task = manager._adapter_import
    waiting.cancel()
    finish.set()
    await asyncio.wait({waiting, task})
    assert not task._log_traceback  # While set, asyncio logs that the exception was never retrieved.
    runtime = await manager.load_bot(CONTEXT, bot('cold'))
    assert manager.bots == [runtime]


@pytest.mark.asyncio
async def test_failed_cold_import_reaches_the_caller_and_the_next_load_retries():
    manager = manager_with(cold=Mock(side_effect=[ModuleNotFoundError('missing SDK'), ProbeAdapter]))
    with pytest.raises(ModuleNotFoundError, match='missing SDK'):
        await manager.load_bot(CONTEXT, bot('cold'))
    runtime = await manager.load_bot(CONTEXT, bot('cold'))
    assert manager.bots == [runtime]
