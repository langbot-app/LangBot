"""Chunked reads of a run's input attachments."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.box.binding import BoxRunContext, run_context
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.agent.runner import input_spool
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction
from langbot_plugin.runtime.io.handler import ActionResponse


class _Adapter:
    def __init__(self, total, *, chunk=1 << 20, error=None, gate=None):
        self.total, self.chunk, self.error, self.gate, self.opened = total, chunk, error, gate, 0

    async def open_file_stream(self, file_id):
        self.opened += 1
        sent = 0
        while sent < self.total:
            size = min(self.chunk, self.total - sent)
            yield bytes([sent // self.chunk % 251]) * size
            sent += size
            if self.gate:
                await self.gate.wait()
        if self.error:
            raise self.error


class _Handler:
    def __init__(self):
        self.actions, self.ap = {}, SimpleNamespace()

    def action(self, name):
        return lambda func: self.actions.setdefault(name, func)

    async def _require_plugin_action_context(self):
        return SimpleNamespace(), None


@pytest.fixture
def make(monkeypatch):
    from langbot.pkg.plugin import handler as plugin_handler
    from langbot.pkg.plugin import input_attachment_actions

    queries = []

    def build(adapter=None, component=None, error=None, *, render=False, service=None):
        component = component or platform_message.File(id='remote', name='clip.mp4')
        query = SimpleNamespace(message_chain=platform_message.MessageChain([component]), adapter=adapter)
        queries.append(query)
        monkeypatch.setattr(
            input_attachment_actions, '_validate_agent_run_session', AsyncMock(return_value=({}, error))
        )
        monkeypatch.setattr(plugin_handler, '_resolve_action_query', lambda *args: query)
        handler = _Handler()
        handler.ap.artifact_service = service
        input_attachment_actions.register(handler)
        action = handler.actions[
            PluginToRuntimeAction.READ_INPUT_ATTACHMENT_CONTENT
            if render
            else PluginToRuntimeAction.READ_INPUT_ATTACHMENT
        ]
        return (lambda **data: action({'run_id': 'run-1', 'ref': 'att-1', **data})), query

    yield build
    for query in queries:
        input_spool.release(query)
    assert input_spool._instance_bytes == 0


@pytest.mark.asyncio
async def test_large_file_is_downloaded_once_and_served_in_bounded_chunks(make):
    total = 60 * 1024 * 1024 + 7
    adapter = _Adapter(total)
    read, _ = make(adapter)
    digest, offset = hashlib.sha256(), 0
    while offset < total:
        response = await read(offset=offset, length=1 << 30)
        assert response.code == 0, response.message
        data = base64.b64decode(response.data['content'])
        assert len(data) <= input_spool.MAX_CHUNK_BYTES and response.data['size'] == total
        digest.update(data)
        offset += len(data)
    expected = hashlib.sha256()
    async for chunk in _Adapter(total).open_file_stream('x'):
        expected.update(chunk)
    assert digest.digest() == expected.digest()
    assert adapter.opened == 1


@pytest.mark.asyncio
async def test_inline_attachment_supports_the_same_protocol(make):
    read, _ = make(component=platform_message.File(name='a.txt', base64='data:text/plain;base64,aGVsbG8='))
    response = await read(offset=1, length=3)
    assert base64.b64decode(response.data['content']) == b'ell'
    assert (response.data['size'], response.data['offset'], response.data['mime_type']) == (5, 1, 'text/plain')
    assert base64.b64decode((await read(offset=5)).data['content']) == b''
    assert (await read(offset=6)).code != 0
    whole = await read()
    assert 'offset' not in whole.data and whole.data['size'] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize('args', [{'offset': -1}, {'offset': True}, {'offset': 0, 'length': -1}, {'offset': 'x'}])
async def test_invalid_ranges_are_rejected(make, args):
    read, query = make(_Adapter(3))
    assert (await read(**args)).code != 0
    assert run_context(query).inputs.spool is None


@pytest.mark.asyncio
async def test_unauthorized_run_and_unknown_ref_cannot_read(make):
    read, query = make(_Adapter(3), error=ActionResponse.error('denied'))
    assert (await read(offset=0)).message == 'denied'
    read, query = make(_Adapter(3))
    assert 'Unknown input attachment' in (await read(ref='att-2', offset=0)).message


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', ['MAX_SPOOLED_ATTACHMENT_BYTES', 'MAX_RUN_SPOOL_BYTES', 'MAX_INSTANCE_SPOOL_BYTES'])
async def test_limits_stop_the_download_and_return_the_storage(make, monkeypatch, limit):
    monkeypatch.setattr(input_spool, limit, 10)
    read, _ = make(_Adapter(64, chunk=4))
    response = await read(offset=0)
    assert response.code != 0 and 'att-1' in response.message
    assert input_spool._instance_bytes == 0


@pytest.mark.asyncio
async def test_reread_budget(make, monkeypatch):
    monkeypatch.setattr(input_spool, 'MAX_RUN_CHUNK_BYTES', 15)
    read, _ = make(_Adapter(10))
    assert (await read(offset=0)).code == 0
    assert 'budget' in (await read(offset=0)).message


@pytest.mark.asyncio
async def test_failed_download_reports_a_safe_reason_and_can_be_retried(make):
    from langbot.pkg.platform.lark_resource import LarkResourceError

    adapter = _Adapter(8, error=RuntimeError('Bearer secret'))
    read, _ = make(adapter)
    response = await read(offset=0)
    assert 'secret' not in response.message and 'RuntimeError' in response.message
    adapter.error = LarkResourceError('HTTP 400 (code 1)')
    assert 'HTTP 400 (code 1)' in (await read(offset=0)).message
    adapter.error = None
    assert (await read(offset=0)).code == 0


@pytest.mark.asyncio
async def test_timeout(make, monkeypatch):
    monkeypatch.setattr(input_spool, '_SPOOL_TIMEOUT_SECONDS', 0.05)
    read, _ = make(_Adapter(8, gate=asyncio.Event()))
    assert 'timed out' in (await read(offset=0)).message


@pytest.mark.asyncio
async def test_run_end_stops_a_download_and_closes_files(make):
    gate = asyncio.Event()
    read, query = make(_Adapter(8, chunk=4, gate=gate))
    task = asyncio.create_task(read(offset=0))
    while not input_spool._instance_bytes:
        await asyncio.sleep(0.01)
    before = len(os.listdir('/proc/self/fd')) if os.path.isdir('/proc/self/fd') else None
    input_spool.release(query)
    gate.set()
    assert 'expired' in (await task).message
    assert input_spool._instance_bytes == 0
    if before is not None:
        assert len(os.listdir('/proc/self/fd')) < before
    assert 'expired' in (await read(offset=0)).message
    run_context(query).close()
    assert 'expired' in (await read(offset=0)).message


@pytest.mark.asyncio
async def test_cancelled_download_returns_the_storage(make):
    read, _ = make(_Adapter(8, chunk=4, gate=asyncio.Event()))
    task = asyncio.create_task(read(offset=0))
    while not input_spool._instance_bytes:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert input_spool._instance_bytes == 0


@pytest.mark.asyncio
async def test_whole_read_still_refuses_files_over_its_limit(make):
    read, _ = make(_Adapter(11 * 1024 * 1024))
    assert 'size limit' in (await read()).message
    read, _ = make(_Adapter(1024))
    assert (await read()).data['size'] == 1024


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'attachments, waiting, claimed', [(True, False, False), (True, True, True), (False, False, True)]
)
async def test_follow_up_with_files_gets_its_own_run(monkeypatch, attachments, waiting, claimed):
    from langbot.pkg.agent.runner import orchestrator as module

    event = SimpleNamespace(
        event_type='message.received',
        source='host_adapter',
        conversation_id='c',
        bot_id='b',
        workspace_id='w',
        thread_id=None,
        input=SimpleNamespace(attachments=['a'] if attachments else [], to_text=lambda: 'follow-up'),
    )
    plan = SimpleNamespace(event=event, binding=SimpleNamespace(runner_id='r', binding_id='chat'), bound_plugins=None)
    host = object.__new__(module.AgentRunOrchestrator)
    host.ap = SimpleNamespace()
    host.query_bridge = SimpleNamespace(build_plan=lambda query: plan)
    host.registry = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(id='r', supports_steering=lambda: True)))
    host._session_registry = SimpleNamespace(find_steering_target=AsyncMock(return_value='run-1'))
    host.interaction_manager = SimpleNamespace(waiting_run_ids=lambda: {'run-1'} if waiting else set())
    host._enqueue_steering = AsyncMock(return_value=True)
    monkeypatch.setattr(module, 'get_query_execution_context', lambda query: SimpleNamespace(workspace_uuid='w'))
    monkeypatch.setattr(module, 'build_mcp_resource_context_addition', AsyncMock(return_value=None))
    assert await module.AgentRunOrchestrator.try_claim_steering_from_query(host, object()) is claimed
    assert host._enqueue_steering.await_count == int(claimed)


_CONTEXT = ExecutionContext('instance', 'workspace', 1)


@pytest.mark.asyncio
async def test_reused_query_starts_each_run_with_an_open_spool(make):
    adapter = _Adapter(5)
    read, query = make(adapter)
    for run_id in ('first', 'second'):
        run = BoxRunContext.start(query, None, _CONTEXT, {})
        run.activate(run_id)
        result = await read(run_id=run_id, offset=0)
        assert result.code == 0, result.message
        assert result.data['size'] == 5
        run.close()
        input_spool.release(query)
        run.release()
        assert not input_spool._instance_bytes
    assert adapter.opened == 2


@pytest.mark.asyncio
async def test_reused_query_starts_each_run_with_a_fresh_budget(make, monkeypatch):
    from langbot.pkg.agent.runner import input_media

    monkeypatch.setattr(input_media, 'MAX_RUN_READ_BYTES', 5)
    read, query = make(component=platform_message.File(name='a.txt', base64='aGVsbG8='))
    for run_id in ('first', 'second'):
        run = BoxRunContext.start(query, run_id, _CONTEXT, {})
        assert (await read(run_id=run_id)).code == 0
        assert 'budget' in (await read(run_id=run_id)).message
        run.release()


@pytest.mark.asyncio
async def test_reused_query_ref_never_reads_the_previous_run_artifact(make, monkeypatch):
    from langbot.pkg.plugin import input_attachment_actions

    monkeypatch.setattr(input_attachment_actions, 'read_artifact_content', AsyncMock(return_value=[]))
    create = AsyncMock(side_effect=[{'id': 'old'}, {'id': 'new'}])
    service = SimpleNamespace(
        create_run_input=create, read_run_input=AsyncMock(side_effect=AssertionError('stale ref'))
    )
    render, query = make(component=platform_message.File(name='a.txt', base64='aGVsbG8='), render=True, service=service)
    for run_id in ('first', 'second'):
        run = BoxRunContext.start(query, run_id, _CONTEXT, {})
        assert (await render(run_id=run_id)).code == 0
        run.release()
    assert [call.args[0].trigger_principal.run_id for call in create.await_args_list] == ['first', 'second']


@pytest.mark.asyncio
async def test_late_read_does_not_charge_a_new_run_or_return_old_content(make, monkeypatch):
    from langbot.pkg.agent.runner import input_media

    arrived = asyncio.Event()
    resume = asyncio.Event()

    async def delayed(*args, **kwargs):
        arrived.set()
        await resume.wait()
        return b'hello', 'text/plain'

    monkeypatch.setattr(input_media, 'read_component_bytes', delayed)
    monkeypatch.setattr(input_media, 'MAX_RUN_READ_BYTES', 5)
    read, query = make()
    first = BoxRunContext.start(query, 'first', _CONTEXT, {})
    pending = asyncio.create_task(read(run_id='first'))
    await asyncio.wait_for(arrived.wait(), 3)
    first.release()
    second = BoxRunContext.start(query, None, _CONTEXT, {})
    resume.set()
    assert 'expired' in (await pending).message
    assert 'expired' in (await read(run_id='first')).message
    second.activate('second')
    assert (await read(run_id='second')).code == 0
    second.release()


@pytest.mark.asyncio
async def test_reused_query_prepare_does_not_inherit_an_old_envelope_ref(make):
    from langbot_plugin.api.entities.builtin.runner.input import AgentInput, InputAttachment
    from langbot.pkg.box.runner import prepare_input_files

    read, query = make()
    for run_id, payload in [('first', b'old'), ('second', b'new')]:
        state = BoxRunContext.start(query, None, _CONTEXT, {})
        attachment = InputAttachment(ref='doc', type='file', content=base64.b64encode(payload).decode())
        prepare_input_files(query, AgentInput(text='read', attachments=[attachment]))
        assert 'expired' in (await read(run_id=run_id, ref='doc')).message
        state.activate(run_id)
        result = await read(run_id=run_id, ref='doc')
        assert base64.b64decode(result.data['content']) == payload
        state.release()


@pytest.mark.asyncio
async def test_late_asset_receipt_cannot_populate_the_next_run(make, monkeypatch):
    from langbot.pkg.plugin import input_attachment_actions

    arrived, resume = asyncio.Event(), asyncio.Event()

    async def create(*args, **kwargs):
        arrived.set()
        await resume.wait()
        return {'id': 'first-run-asset'}

    render_content = AsyncMock(return_value=[])
    monkeypatch.setattr(input_attachment_actions, 'read_artifact_content', render_content)
    render, query = make(
        component=platform_message.File(name='a.txt', base64='aGVsbG8='),
        render=True,
        service=SimpleNamespace(create_run_input=create),
    )
    first = BoxRunContext.start(query, 'first', _CONTEXT, {})
    task = asyncio.create_task(render(run_id='first'))
    await asyncio.wait_for(arrived.wait(), 3)
    first.release()
    second = BoxRunContext.start(query, 'second', _CONTEXT, {})
    resume.set()
    assert 'expired' in (await task).message
    assert not first.inputs.artifact_refs and not second.inputs.artifact_refs
    assert second.inputs.read_bytes == 0
    render_content.assert_not_awaited()
    second.release()
