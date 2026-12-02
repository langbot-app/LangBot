from __future__ import annotations

import asyncio
import contextvars
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.plugin import connector as connector_module
from langbot.pkg.plugin import handler as handler_module
from langbot.pkg.plugin.handler import RuntimeConnectionHandler
from langbot_plugin.entities.io.actions.enums import CommonAction
from langbot_plugin.entities.io.context import InstallationBinding
from langbot_plugin.entities.io.errors import ActionCallError, ActionCallTimeoutError, ConnectionClosedError
from langbot_plugin.entities.io.resp import ActionResponse
from langbot_plugin.runtime.io.connection import Connection
from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV
from langbot_plugin.runtime.io.handler import MAX_STREAM_QUEUE_SIZE


class _FakeConnection(Connection):
    def __init__(self, frames: list[str] | None = None):
        self.sent: list[str] = []
        self.frames = list(frames or [])
        self.send_completed = asyncio.Event()
        self.release = asyncio.Event()
        self.receive_started = asyncio.Event()

    async def send(self, message: str) -> None:
        self.sent.append(message)
        self.send_completed.set()

    async def receive(self) -> str:
        self.receive_started.set()
        if self.frames:
            return self.frames.pop(0)
        await self.release.wait()
        raise ConnectionClosedError('peer EOF')

    async def close(self) -> None:
        self.release.set()


@pytest.fixture
async def runtime_handler(tmp_path, monkeypatch):
    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path))
    app = SimpleNamespace(logger=Mock(), deployment=SimpleNamespace(mode='oss'))
    instance = RuntimeConnectionHandler(_FakeConnection(), None, app)
    yield instance
    await instance.close()


@pytest.mark.asyncio
async def test_response_correlation_ignores_wrong_and_malformed_frames(runtime_handler):
    call = asyncio.create_task(runtime_handler.call_action(CommonAction.PING, {}, timeout=1))
    connection = runtime_handler.conn
    await connection.send_completed.wait()
    assert len(connection.sent) == 1
    seq_id = json.loads(connection.sent[0])['seq_id']

    await runtime_handler._route_response(
        seq_id + 1,
        {'seq_id': seq_id + 1, 'code': 0, 'message': 'success', 'data': {'wrong': True}},
    )
    await runtime_handler._route_response(
        seq_id,
        {'seq_id': seq_id, 'code': 'malformed', 'message': 'success', 'data': {}},
    )
    assert not call.done()

    await runtime_handler._route_response(
        seq_id,
        {'seq_id': seq_id, 'code': 0, 'message': 'success', 'data': {'pong': True}},
    )
    assert await call == {'pong': True}
    assert runtime_handler.resp_waiters == {}


@pytest.mark.asyncio
async def test_disconnect_propagates_to_pending_call_and_cleans_waiter(runtime_handler):
    call = asyncio.create_task(runtime_handler.call_action(CommonAction.PING, {}, timeout=None))
    connection = runtime_handler.conn
    assert isinstance(connection, _FakeConnection)
    await connection.send_completed.wait()

    run_task = asyncio.create_task(runtime_handler.run())
    await connection.receive_started.wait()
    connection.release.set()
    await run_task

    with pytest.raises(ConnectionClosedError, match='peer EOF'):
        await call
    assert runtime_handler.resp_waiters == {}


@pytest.mark.asyncio
async def test_timeout_and_cancellation_remove_pending_waiters(runtime_handler):
    with pytest.raises(ActionCallTimeoutError):
        await runtime_handler.call_action(CommonAction.PING, {}, timeout=0)
    assert runtime_handler.resp_waiters == {}

    runtime_handler.conn.send_completed.clear()
    call = asyncio.create_task(runtime_handler.call_action(CommonAction.PING, {}, timeout=None))
    await runtime_handler.conn.send_completed.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert runtime_handler.resp_waiters == {}


@pytest.mark.asyncio
async def test_malformed_frame_does_not_stop_following_action(runtime_handler):
    invoked = asyncio.Event()
    connection = _FakeConnection(
        [
            '{malformed',
            json.dumps({'seq_id': 1, 'action': CommonAction.PING.value, 'data': {}}),
        ]
    )
    runtime_handler.conn = connection
    runtime_handler.validate_inbound_action_context = lambda _action, context: context

    async def ping(_data):
        invoked.set()
        return ActionResponse.success({})

    runtime_handler.actions[CommonAction.PING.value] = ping
    run_task = asyncio.create_task(runtime_handler.run())
    await invoked.wait()
    await connection.send_completed.wait()
    connection.release.set()
    await run_task
    assert any(json.loads(message).get('seq_id') == 1 for message in connection.sent)


@pytest.mark.asyncio
async def test_stream_response_buffer_is_bounded(runtime_handler):
    seq_id = 42
    queue = handler_module.handler._StreamQueue()
    runtime_handler.resp_queues[seq_id] = queue
    for index in range(MAX_STREAM_QUEUE_SIZE + 1):
        await runtime_handler._route_response(
            seq_id,
            {
                'seq_id': seq_id,
                'code': 0,
                'message': 'success',
                'data': {'index': index},
                'stream_index': index + 1,
                'chunk_status': 'continue',
            },
            wire_size=1,
        )

    assert seq_id not in runtime_handler.resp_queues
    assert queue.qsize() == 1
    assert isinstance(queue.get_nowait(), ActionCallError)


def test_installation_scope_applies_to_file_transfer_context():
    runtime_handler = object.__new__(RuntimeConnectionHandler)
    runtime_handler._current_action_context = contextvars.ContextVar('current', default=None)
    runtime_handler._bound_action_context = None
    runtime_handler._outbound_installation_context = contextvars.ContextVar(
        'outbound', default=handler_module._OUTBOUND_INSTALLATION_CONTEXT_UNSET
    )
    binding = InstallationBinding(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=1,
        artifact_digest='a' * 64,
    )

    with runtime_handler.installation_scope(binding):
        assert runtime_handler.resolve_effective_action_context() == binding


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('method_name', 'result', 'args'),
    [
        ('get_plugin_icon', {'plugin_icon_file_key': 'file-key', 'mime_type': 'image/png'}, ('author', 'plugin')),
        ('get_plugin_readme', {'readme_file_key': 'file-key'}, ('author', 'plugin')),
        ('get_plugin_assets', {'file_file_key': 'file-key', 'mime_type': 'text/plain'}, ('author', 'plugin', 'x')),
        ('get_plugin_package', {'package_file_key': 'file-key'}, ('author', 'plugin')),
    ],
)
async def test_file_consumers_delete_key_when_read_fails(method_name, result, args):
    runtime_handler = object.__new__(RuntimeConnectionHandler)
    runtime_handler.call_action = AsyncMock(return_value=result)
    runtime_handler.read_local_file = AsyncMock(side_effect=OSError('read failed'))
    runtime_handler.delete_local_file = AsyncMock()

    with pytest.raises(OSError, match='read failed'):
        await getattr(runtime_handler, method_name)(*args)
    runtime_handler.delete_local_file.assert_awaited_once_with('file-key')


@pytest.mark.asyncio
async def test_file_cleanup_runs_when_read_is_cancelled():
    runtime_handler = object.__new__(RuntimeConnectionHandler)
    runtime_handler.read_local_file = AsyncMock(side_effect=asyncio.CancelledError)
    runtime_handler.delete_local_file = AsyncMock()

    with pytest.raises(asyncio.CancelledError):
        await runtime_handler._read_and_delete_local_file('file-key')
    runtime_handler.delete_local_file.assert_awaited_once_with('file-key')


@pytest.mark.asyncio
async def test_file_cleanup_finishes_when_cancelled_during_delete():
    runtime_handler = object.__new__(RuntimeConnectionHandler)
    runtime_handler.read_local_file = AsyncMock(return_value=b'data')
    started = asyncio.Event()
    release = asyncio.Event()

    async def delete(_file_key):
        started.set()
        await release.wait()

    runtime_handler.delete_local_file = delete
    task = asyncio.create_task(runtime_handler._read_and_delete_local_file('file-key'))
    await started.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_set_plugin_config_closes_stream_on_cancellation():
    runtime_handler = object.__new__(RuntimeConnectionHandler)
    runtime_handler.ap = SimpleNamespace(persistence_mgr=SimpleNamespace(execute_async=AsyncMock()))
    runtime_handler.require_outbound_installation_context = Mock(
        return_value=SimpleNamespace(workspace_uuid='workspace-a')
    )
    started = asyncio.Event()
    release = asyncio.Event()

    class PendingStream:
        def __init__(self):
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            started.set()
            await release.wait()
            raise StopAsyncIteration

        async def aclose(self):
            self.closed = True

    stream = PendingStream()
    runtime_handler.call_action_generator = Mock(return_value=stream)
    task = asyncio.create_task(runtime_handler.set_plugin_config('author', 'plugin', {}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stream.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('method_name', 'args'),
    [
        ('install_plugin', ('local', {})),
        ('upgrade_plugin', ('author', 'plugin')),
        ('delete_plugin', ('author', 'plugin')),
    ],
)
async def test_stream_wrappers_close_generator_on_cancellation(method_name, args):
    runtime_handler = object.__new__(RuntimeConnectionHandler)
    started = asyncio.Event()
    release = asyncio.Event()

    class PendingStream:
        def __init__(self):
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            started.set()
            await release.wait()
            raise StopAsyncIteration

        async def aclose(self):
            self.closed = True

    stream = PendingStream()
    runtime_handler.call_action_generator = Mock(return_value=stream)
    outer = getattr(runtime_handler, method_name)(*args)
    task = asyncio.create_task(anext(outer))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await outer.aclose()
    assert stream.closed


@pytest.mark.asyncio
async def test_plugin_ready_timeout_uses_monotonic_clock(monkeypatch):
    from unit_tests.plugin.test_connector_ping import make_connector

    connector = make_connector()
    connector.get_plugin_info = AsyncMock(return_value=None)
    monkeypatch.setattr(connector_module.time, 'time', lambda: 0.0)
    ticks = iter([0.0, 2.0])
    monkeypatch.setattr(connector_module.time, 'monotonic', lambda: next(ticks, 2.0))
    sleep = AsyncMock(side_effect=AssertionError('wall-clock deadline was ignored'))
    monkeypatch.setattr(connector_module.asyncio, 'sleep', sleep)

    with pytest.raises(RuntimeError, match='failed to start'):
        await connector._wait_for_installed_plugin_ready('author', 'plugin', None, timeout=1)
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_local_file_after_read_survives_repeated_cancellations_while_waiting_on_lock():
    runtime_handler = object.__new__(RuntimeConnectionHandler)
    transfer_lock = asyncio.Lock()
    entered_delete = asyncio.Event()
    finished_delete = False

    async def delete_local_file(_file_key: str) -> None:
        nonlocal finished_delete
        entered_delete.set()
        async with transfer_lock:
            finished_delete = True

    runtime_handler.delete_local_file = delete_local_file

    await transfer_lock.acquire()
    task = asyncio.create_task(runtime_handler._delete_local_file_after_read('file-key-1'))
    await entered_delete.wait()

    # Cancel twice while delete_local_file is blocked on the transfer lock.
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not finished_delete

    transfer_lock.release()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished_delete
