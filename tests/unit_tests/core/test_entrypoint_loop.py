import asyncio
import sys
from types import SimpleNamespace

import pytest

from langbot import __main__ as entry


@pytest.mark.parametrize('platform, available', [('linux', False), ('win32', True), ('darwin', True)])
def test_entry_loop_falls_back_to_asyncio(monkeypatch, platform, available):
    sentinel = object()
    monkeypatch.setattr(sys, 'platform', platform)
    monkeypatch.setitem(sys.modules, 'uvloop', SimpleNamespace(new_event_loop=lambda: None) if available else None)
    monkeypatch.setattr(asyncio, 'new_event_loop', lambda: sentinel)
    assert entry._new_event_loop() is sentinel


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux entrypoint')
def test_linux_entry_loop_handles_thread_wakeup_and_keeps_the_process_policy():
    uvloop = pytest.importorskip('uvloop')
    factory = asyncio.new_event_loop
    loop = entry._new_event_loop()
    try:
        assert isinstance(loop, uvloop.Loop)
        assert loop.run_until_complete(asyncio.to_thread(lambda: 42)) == 42
        loop.run_until_complete(loop.shutdown_default_executor())
    finally:
        loop.close()
    fallback = factory()
    try:
        assert not isinstance(fallback, uvloop.Loop)
    finally:
        fallback.close()


@pytest.mark.parametrize('argv, server', [(['migrate', '--cloud'], False), (['--debug'], True)])
def test_entrypoint_uses_the_server_loop_only_for_serving(monkeypatch, tmp_path, argv, server):
    from langbot.pkg.utils import tiktoken_cache

    selected = []
    running = []

    def server_loop():
        selected.append(True)
        return asyncio.new_event_loop()

    async def invoke(loop, args):
        assert asyncio.get_running_loop() is loop
        assert args.command == (None if server else 'migrate')
        running.append(loop)

    monkeypatch.setattr(sys, 'argv', ['langbot', *argv])
    monkeypatch.setattr(entry.paths, 'get_data_root', lambda: tmp_path)
    monkeypatch.setattr(entry.paths, 'get_data_path', lambda name: tmp_path / name)
    monkeypatch.setattr(tiktoken_cache, 'ensure_offline_tiktoken_cache', lambda _: None)
    monkeypatch.setattr(entry, 'main_entry', invoke)
    monkeypatch.setattr(entry, '_new_event_loop', server_loop)
    entry.main()
    assert bool(selected) is server
    assert len(running) == 1 and running[0].is_closed()
