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


@pytest.fixture
def entry_data(monkeypatch, tmp_path):
    from langbot.pkg.utils import tiktoken_cache

    monkeypatch.setattr(entry.paths, 'get_data_root', lambda: tmp_path)
    monkeypatch.setattr(entry.paths, 'get_data_path', lambda name: tmp_path / name)
    monkeypatch.setattr(tiktoken_cache, 'ensure_offline_tiktoken_cache', lambda _: None)


@pytest.mark.parametrize('argv, server', [(['migrate', '--cloud'], False), (['--debug'], True)])
def test_entrypoint_uses_the_server_loop_only_for_serving(monkeypatch, entry_data, argv, server):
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
    monkeypatch.setattr(entry, 'main_entry', invoke)
    monkeypatch.setattr(entry, '_new_event_loop', server_loop)
    entry.main()
    assert bool(selected) is server
    assert len(running) == 1 and running[0].is_closed()


@pytest.mark.parametrize('backend', ['asyncio', 'uvloop'])
def test_entrypoint_drains_live_websocket_tasks_before_closing(monkeypatch, entry_data, backend):
    from quart import Quart, websocket

    from langbot.pkg.api.http.controller.groups.pipelines.websocket_chat import (
        create_scoped_duplex_tasks,
        wait_for_duplex_tasks,
    )
    from langbot.pkg.utils import bounded_executor

    factory = asyncio.new_event_loop if backend == 'asyncio' else pytest.importorskip('uvloop').new_event_loop
    app = Quart(__name__)
    ready = asyncio.Event()
    started = set()
    tasks = []
    closed = []

    async def direction():
        started.add(asyncio.current_task())
        if len(started) == 2:
            ready.set()
        try:
            await asyncio.Future()
        finally:
            closed.append(bounded_executor.current_blocking_work_scope())

    @app.websocket('/chat')
    async def chat():
        tasks.extend(create_scoped_duplex_tasks(direction(), direction(), 'workspace'))
        try:
            await wait_for_duplex_tasks(*tasks)
        finally:
            closed.append(websocket.path)

    async def invoke(loop, args):
        async def send(message):
            pass

        queue = asyncio.Queue()
        scope = {
            'type': 'websocket',
            'path': '/chat',
            'scheme': 'ws',
            'query_string': b'',
            'headers': [(b'host', b'localhost')],
            'http_version': '1.1',
        }
        connection = asyncio.create_task(app(scope, queue.get, send))
        await asyncio.wait_for(ready.wait(), 5)
        # The ASGI server can stop waiting while the WebSocket handler is still live.
        connection.cancel()
        await asyncio.gather(connection, return_exceptions=True)

    monkeypatch.setattr(sys, 'argv', ['langbot'])
    monkeypatch.setattr(entry, 'main_entry', invoke)
    monkeypatch.setattr(entry, '_new_event_loop', factory)
    entry.main()
    assert sorted(closed) == ['/chat', 'workspace', 'workspace']
    assert all(task.done() for task in tasks)
