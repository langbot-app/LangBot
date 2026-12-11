"""Exercise the Core connector and the in-tree SDK handler over queued JSON frames."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
from hypothesis import given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
from langbot_plugin.entities.io.actions.enums import CommonAction
from langbot_plugin.entities.io.errors import ActionCallTimeoutError, ConnectionClosedError

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.plugin import connector as module
from unit_tests.plugin.test_connector_ping import make_connector


async def inline_codec(function, *args):
    """Keep JSON encoding and validation on the controlled event loop."""
    return function(*args)


class Wire:
    def __init__(self):
        self.sent = asyncio.Queue()
        self.incoming = asyncio.Queue()

    async def send(self, frame):
        self.sent.put_nowait(json.loads(frame))

    async def receive(self):
        frame = await self.incoming.get()
        if frame is None:
            raise ConnectionClosedError('peer disconnected')
        return frame

    def reply(self, seq_id, data):
        self.incoming.put_nowait(json.dumps(dict(seq_id=seq_id, code=0, message='ok', data=data)))

    async def close(self):
        self.incoming.put_nowait(None)


@pytest.mark.asyncio
@scaled_settings(max_examples=12, deadline=None)
@given(rounds=st.lists(st.permutations((0, 1, 2)), min_size=2, max_size=4))
async def test_dispatch_across_transport_generations(rounds):
    connector = make_connector()
    context = ExecutionContext(instance_uuid='instance', workspace_uuid='workspace', placement_generation=1)
    connector._validate_execution_context = AsyncMock(return_value=context)
    connector._synchronize_workspace = AsyncMock(return_value=[])
    connector._prepare_connected_runtime = AsyncMock()
    wires = asyncio.Queue()
    baseline = asyncio.all_tasks()
    calls = []
    retired = None

    class Transport:
        def __init__(self, **kwargs):
            self.wire = Wire()
            wires.put_nowait(self.wire)

        async def run(self, callback):
            await callback(self.wire)

    async def dispatch(token):
        await connector.require_workspace_context(context)
        with connector.handler.installation_scope(None):
            return await connector.handler.call_action(CommonAction.PING, {'token': token})

    with (
        patch('langbot_plugin.runtime.io.handler.run_blocking_with_backpressure', inline_codec),
        patch.object(module.constants, 'instance_id', 'instance'),
        patch.object(connector, 'select_runtime_transport', return_value='stdio'),
        patch.object(module.stdio_client_controller, 'StdioClientController', Transport),
    ):
        try:
            async with asyncio.timeout(8):
                for generation, order in enumerate(rounds):
                    connector.schedule_reconnect()
                    recovery = connector._reconnect_task
                    wire = await wires.get()
                    ping = await wire.sent.get()
                    handler = connector.handler
                    for token in range(3):
                        calls.append(asyncio.create_task(dispatch(token)))
                        connector.schedule_reconnect()
                        assert connector._reconnect_task is recovery
                    await asyncio.sleep(0)
                    assert all(not task.done() for task in calls)
                    assert wire.sent.empty()
                    wire.reply(ping['seq_id'], {})
                    config = await wire.sent.get()
                    # Exercise sequence ID reuse on independent connections.
                    handler.seq_id_index = 100
                    wire.reply(config['seq_id'], {})
                    await recovery

                    requests = [await wire.sent.get() for _ in calls]
                    seq = {req['data']['token']: req['seq_id'] for req in requests}
                    assert set(seq) == set(order)
                    if retired is not None:
                        old_handler, old_seq = retired
                        assert old_seq in seq.values()
                        await old_handler._route_response(
                            old_seq, dict(seq_id=old_seq, code=0, message='ok', data={'wrong': 'old transport'})
                        )
                    with handler.installation_scope(None), pytest.raises(ActionCallTimeoutError):
                        await handler.call_action(CommonAction.PING, {}, timeout=0)
                    expired = await wire.sent.get()
                    assert set(handler.resp_waiters) == set(seq.values())
                    wire.reply(expired['seq_id'], {'wrong': 'expired'})
                    wire.reply(-1, {'wrong': 'unknown'})
                    for token in order[:-1]:
                        payload = {'generation': generation, 'token': token}
                        wire.reply(seq[token], payload)
                        assert await calls[token] == payload
                        wire.reply(seq[token], {'wrong': 'duplicate'})
                    await wire.close()
                    with pytest.raises(ConnectionClosedError):
                        await calls[order[-1]]
                    await connector._transport_task
                    assert not handler.resp_waiters and not handler.resp_queues
                    assert not hasattr(connector, 'handler')
                    assert connector.runtime_disconnect_callback.await_count == generation + 1
                    assert wires.empty() and wire.sent.empty()
                    retired = handler, seq[order[-1]]
                    calls.clear()
        finally:
            await connector.aclose()
            for task in calls:
                task.cancel()
            await asyncio.gather(*calls, return_exceptions=True)
    assert asyncio.all_tasks() == baseline


@pytest.mark.asyncio
async def test_peer_disconnect_retires_inbound_action_before_reader_exits(monkeypatch):
    monkeypatch.setattr('langbot_plugin.runtime.io.handler.run_blocking_with_backpressure', inline_codec)
    wire = Wire()
    handler = module.handler.RuntimeConnectionHandler(wire, AsyncMock(return_value=False), make_connector().ap)
    entered = asyncio.Event()
    finished = asyncio.Event()
    release = asyncio.Event()

    @handler.action(CommonAction.PING)
    async def blocked_action(data):
        entered.set()
        try:
            await release.wait()
        finally:
            finished.set()

    reader = asyncio.create_task(handler.run())
    try:
        wire.incoming.put_nowait(json.dumps(dict(seq_id=1, action=CommonAction.PING.value, data={})))
        await asyncio.wait_for(entered.wait(), timeout=2)
        inbound = handler._action_tasks_by_seq[1]
        await wire.close()
        await asyncio.wait_for(reader, timeout=2)
        assert finished.is_set() and inbound.done()
        assert not handler._action_tasks_by_seq
    finally:
        for task in list(handler._action_tasks):
            task.cancel()
        reader.cancel()
        await asyncio.gather(reader, *handler._action_tasks, return_exceptions=True)
