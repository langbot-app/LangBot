"""Chunked reads of a run's input attachments."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.agent.runner.run_inputs import InputGrant
from langbot.pkg.agent.runner.run_context import RunContext, run_context
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.agent.runner import input_spool, run_inputs
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction
from langbot_plugin.runtime.io.handler import ActionResponse


def test_run_file_services_do_not_import_a_sandbox():
    """All execution backends share these modules, even without a sandbox."""
    import ast
    import inspect

    from langbot.pkg.agent.runner import errors, input_media, output_files, runtime_files, runtime_results
    from langbot.pkg.plugin import input_attachment_actions, output_file_actions

    for module in (
        errors,
        input_media,
        input_spool,
        run_inputs,
        output_files,
        runtime_files,
        runtime_results,
        input_attachment_actions,
        output_file_actions,
    ):
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                prefix = node.module or '' if isinstance(node, ast.ImportFrom) else ''
                for alias in node.names:
                    assert 'box' not in f'{prefix}.{alias.name}'.split('.'), (module.__name__, ast.unparse(node))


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
    from langbot.pkg.plugin import input_attachment_actions

    queries = []

    def build(adapter=None, component=None, error=None, *, render=False, service=None):
        component = component or platform_message.File(id='remote', name='clip.mp4')
        query = SimpleNamespace(message_chain=platform_message.MessageChain([component]), adapter=adapter)
        queries.append(query)
        monkeypatch.setattr(
            input_attachment_actions, '_validate_agent_run_session', AsyncMock(return_value=({}, error))
        )
        monkeypatch.setattr(input_attachment_actions, '_resolve_action_query', lambda *args: query)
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
        run_context(query).inputs.close()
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
async def test_runtime_and_sdk_share_one_download_after_range_validation(make):
    from langbot.pkg.agent.runner.runtime_files import read_input

    adapter = _Adapter(8, chunk=4)
    read, query = make(adapter)
    session = {
        'run_id': 'run-1',
        'execution_query': query,
        'authorization': {'available_apis': {'input_attachments': True}},
    }
    with pytest.raises(ValueError):
        await read_input(None, None, session, {'ref': 'att-1', 'length': input_spool.MAX_CHUNK_BYTES + 1})
    assert adapter.opened == 0
    binary, sdk = await asyncio.gather(
        read_input(None, None, session, {'ref': 'att-1', 'length': 3, 'offset': 3}),
        read(offset=3, length=3),
    )
    assert binary == (bytes([0, 1, 1]), 8)
    assert sdk.code == 0 and base64.b64decode(sdk.data['content']) == binary[0]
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
async def test_unrelated_exception_with_same_name_cannot_expose_details(make):
    class LarkResourceError(Exception):
        pass

    read, _ = make(_Adapter(8, error=LarkResourceError('Bearer secret')))
    response = await read(offset=0)
    assert response.code != 0 and 'LarkResourceError' in response.message and 'secret' not in response.message


@pytest.mark.asyncio
async def test_spool_limit_survives_downloads_on_another_event_loop(monkeypatch):
    create = input_spool.tempfile.TemporaryFile
    files = []

    def opened(*args, **kwargs):
        files.append(create(*args, **kwargs))
        return files[-1]

    monkeypatch.setattr(input_spool.tempfile, 'TemporaryFile', opened)
    component = platform_message.File(id='remote', name='file')
    release = asyncio.Event()
    blocked = _Adapter(1, gate=release)

    async def download(adapter):
        spool = input_spool.RunSpool()
        try:
            await spool.acquire(component, adapter, limit=None)
        finally:
            spool.close()

    tasks = [asyncio.create_task(download(blocked)) for _ in range(5)]
    try:
        await asyncio.sleep(0)
        assert blocked.opened == 4 and sum(not f.closed for f in files) == 4
        await asyncio.to_thread(asyncio.run, download(_Adapter(1)))
        tasks.append(asyncio.create_task(download(blocked)))
        await asyncio.sleep(0)
        assert blocked.opened == 4 and sum(not f.closed for f in files) == 4
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert blocked.opened == 6 and all(f.closed for f in files)
    assert asyncio.get_running_loop() not in input_spool._instance_gates
    assert input_spool._instance_bytes == 0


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
    run_context(query).inputs.close()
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
        run = RunContext.start(query, None, _CONTEXT)
        run.activate(run_id)
        result = await read(run_id=run_id, offset=0)
        assert result.code == 0, result.message
        assert result.data['size'] == 5
        run.close()
        run_context(query).inputs.close()
        run.release()
        assert not input_spool._instance_bytes
    assert adapter.opened == 2


@pytest.mark.asyncio
async def test_reused_query_starts_each_run_with_a_fresh_budget(make, monkeypatch):
    from langbot.pkg.agent.runner import input_media

    monkeypatch.setattr(input_media, 'MAX_RUN_READ_BYTES', 5)
    read, query = make(component=platform_message.File(name='a.txt', base64='aGVsbG8='))
    for run_id in ('first', 'second'):
        run = RunContext.start(query, run_id, _CONTEXT)
        assert (await read(run_id=run_id)).code == 0
        assert 'budget' in (await read(run_id=run_id)).message
        run.release()


@pytest.mark.asyncio
async def test_reused_query_ref_never_reads_the_previous_run_artifact(make, monkeypatch):
    monkeypatch.setattr(run_inputs, 'read_artifact_content', AsyncMock(return_value=[]))
    create = AsyncMock(side_effect=[{'id': 'old'}, {'id': 'new'}])
    service = SimpleNamespace(
        create_run_input=create, read_run_input=AsyncMock(side_effect=AssertionError('stale ref'))
    )
    render, query = make(component=platform_message.File(name='a.txt', base64='aGVsbG8='), render=True, service=service)
    for run_id in ('first', 'second'):
        run = RunContext.start(query, run_id, _CONTEXT)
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
    first = RunContext.start(query, 'first', _CONTEXT)
    pending = asyncio.create_task(read(run_id='first'))
    await asyncio.wait_for(arrived.wait(), 3)
    first.release()
    second = RunContext.start(query, None, _CONTEXT)
    resume.set()
    assert 'expired' in (await pending).message
    assert 'expired' in (await read(run_id='first')).message
    second.activate('second')
    assert (await read(run_id='second')).code == 0
    second.release()


@pytest.mark.asyncio
async def test_reused_query_prepare_does_not_inherit_an_old_envelope_ref(make):
    from langbot_plugin.api.entities.builtin.runner.input import AgentInput, InputAttachment

    read, query = make()
    for run_id, payload in [('first', b'old'), ('second', b'new')]:
        state = RunContext.start(query, None, _CONTEXT)
        attachment = InputAttachment(ref='doc', type='file', content=base64.b64encode(payload).decode())
        run_context(query).inputs.prepare(query, AgentInput(text='read', attachments=[attachment]))
        assert 'expired' in (await read(run_id=run_id, ref='doc')).message
        state.activate(run_id)
        result = await read(run_id=run_id, ref='doc')
        assert base64.b64decode(result.data['content']) == payload
        assert state.box is None
        state.release()


@pytest.mark.asyncio
async def test_late_asset_receipt_cannot_populate_the_next_run(make, monkeypatch):
    arrived, resume = asyncio.Event(), asyncio.Event()

    async def create(*args, **kwargs):
        arrived.set()
        await resume.wait()
        return {'id': 'first-run-asset'}

    render_content = AsyncMock(return_value=[])
    monkeypatch.setattr(run_inputs, 'read_artifact_content', render_content)
    render, query = make(
        component=platform_message.File(name='a.txt', base64='aGVsbG8='),
        render=True,
        service=SimpleNamespace(create_run_input=create),
    )
    first = RunContext.start(query, 'first', _CONTEXT)
    task = asyncio.create_task(render(run_id='first'))
    await asyncio.wait_for(arrived.wait(), 3)
    first.release()
    second = RunContext.start(query, 'second', _CONTEXT)
    resume.set()
    assert 'expired' in (await task).message
    assert not first.inputs.entries and not second.inputs.entries
    assert second.inputs.read_bytes == 0
    render_content.assert_not_awaited()
    second.release()


@pytest.mark.asyncio
async def test_whole_then_chunk_uses_one_snapshot_even_when_memory_spills(make, monkeypatch):
    start = input_spool._memory_bytes
    monkeypatch.setattr(input_spool, 'MAX_INSTANCE_MEMORY_BYTES', start + 4)
    first, a = make(_Adapter(4))
    assert (await first()).code == 0
    second, b = make(_Adapter(8, chunk=4))
    assert (await second()).code == 0
    assert input_spool._memory_bytes == start + 4
    assert input_spool._instance_bytes == 8
    assert base64.b64decode((await second(offset=3, length=3)).data['content']) == b'\x00\x01\x01'
    assert b.adapter.opened == 1
    for q in (a, b):
        run_context(q).inputs.close()
        run_context(q).inputs.close()
    assert input_spool._memory_bytes == start and input_spool._instance_bytes == 0


@pytest.mark.asyncio
async def test_cancelled_first_reader_leaves_one_acquisition_for_next_reader(make):
    gate = asyncio.Event()
    adapter = _Adapter(8, chunk=4, gate=gate)
    read, q = make(adapter)
    first = asyncio.create_task(read(offset=0))
    async with asyncio.timeout(3):
        while input_spool._instance_bytes != 4:
            await asyncio.sleep(0.001)
        other = asyncio.create_task(read())
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        gate.set()
        assert (await other).code == 0
    assert adapter.opened == 1 and run_context(q).inputs.read_bytes == 8


@pytest.mark.asyncio
async def test_chunk_keeps_stream_limit_after_cancelled_narrow_read(make, monkeypatch):
    gate = asyncio.Event()
    monkeypatch.setattr(input_spool.input_media, 'MAX_ATTACHMENT_BYTES', 4)
    adapter = _Adapter(8, chunk=4, gate=gate)
    read, _ = make(adapter)
    first = asyncio.create_task(read())
    async with asyncio.timeout(3):
        while not adapter.opened:
            await asyncio.sleep(0)
        other = asyncio.create_task(read(offset=4))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        gate.set()
        assert base64.b64decode((await other).data['content']) == b'\x01' * 4
        assert 'size limit' in (await read()).message
    assert adapter.opened == 2


@pytest.mark.asyncio
async def test_non_stream_lookup_still_has_spool_timeout(make, monkeypatch):
    async def blocked(_):
        await asyncio.Event().wait()

    monkeypatch.setattr(input_spool, '_SPOOL_TIMEOUT_SECONDS', 0.05)
    read, _ = make(SimpleNamespace(get_file_url=blocked))
    assert 'timed out' in (await asyncio.wait_for(read(offset=0), 2)).message


@pytest.mark.asyncio
@pytest.mark.parametrize('io', ['read', 'write'])
async def test_repeated_cancellation_does_not_close_file_under_worker(make, monkeypatch, io):
    import threading

    started, resume = threading.Event(), threading.Event()
    real = input_spool.tempfile.TemporaryFile
    files = []

    def opened(*args, **kwargs):
        f = real(*args, **kwargs)
        files.append(f)
        op = getattr(f, io)

        def slow(*args):
            started.set()
            assert resume.wait(5)
            return op(*args)

        setattr(f, io, slow)
        return f

    monkeypatch.setattr(input_spool.tempfile, 'TemporaryFile', opened)
    read, q = make(_Adapter(8))
    task = asyncio.create_task(read(offset=0))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        await asyncio.sleep(0)
        run_context(q).inputs.close()
        task.cancel()
        await asyncio.sleep(0)
        assert not run_context(q).inputs.drained.is_set()
        assert not files[0].closed and input_spool._instance_bytes == 8
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
    await asyncio.wait_for(run_context(q).inputs.drained.wait(), 3)
    assert files[0].closed and input_spool._instance_bytes == 0
    assert (await read(offset=0)).code != 0


@pytest.mark.asyncio
async def test_offset_contention_serializes_the_file_cursor_and_final_chunk_budget(make, monkeypatch):
    adapter = _Adapter(64, chunk=4)
    read, query = make(adapter)
    offsets = [5, 46, 12, 1, 30, 50, 33, 15, 17, 31, 56, 27]
    monkeypatch.setattr(input_spool, 'MAX_RUN_CHUNK_BYTES', len(offsets) * 7)
    answers = await asyncio.gather(*(read(offset=i, length=7) for i in offsets))
    for i, answer in zip(offsets, answers, strict=True):
        assert answer.code == 0
        assert base64.b64decode(answer.data['content']) == bytes(n // 4 for n in range(i, i + 7))
    assert 'budget' in (await read(offset=0, length=1)).message
    assert (await read()).code == 0
    assert run_context(query).inputs.read_bytes == 64 and adapter.opened == 1


@pytest.mark.asyncio
async def test_same_query_cannot_reuse_snapshot_after_context_changes(make):
    read, query = make(_Adapter(5))
    query._execution_context = _CONTEXT
    assert (await read()).code == 0
    from langbot.pkg.agent.runner.errors import RunValidationError

    try:
        query._execution_context = ExecutionContext('instance', 'other', 1)
        with pytest.raises(RunValidationError, match='active execution context'):
            await read()
    finally:
        query._execution_context = _CONTEXT
    assert query.adapter.opened == 1


@pytest.mark.asyncio
async def test_stream_fails_before_open_without_exposing_adapter_details(make):
    def fail(_):
        raise RuntimeError('private data')

    read, _ = make(SimpleNamespace(open_file_stream=fail))
    message = (await read(offset=0)).message
    assert 'RuntimeError' in message and 'private data' not in message


@pytest.mark.asyncio
async def test_disk_exhaustion_never_publishes_failed_spill(make, monkeypatch):
    read, query = make(_Adapter(8))
    monkeypatch.setattr(input_spool, 'MAX_RUN_MEMORY_BYTES', 0)
    monkeypatch.setattr(input_spool, 'MAX_INSTANCE_SPOOL_BYTES', 7)
    assert 'storage' in (await read()).message.lower()
    assert input_spool._instance_bytes == 0 and not run_context(query).inputs.read_bytes
    monkeypatch.setattr(input_spool, 'MAX_INSTANCE_SPOOL_BYTES', 8)
    assert (await read()).code == 0
    assert (await read(offset=0)).code == 0
    assert query.adapter.opened == 2


@pytest.mark.asyncio
async def test_upload_close_discards_inflight_bytes_and_blocks_new_reads():
    spool = input_spool.RunSpool()
    before = input_spool._memory_bytes

    async def close_during_read(assets, *, cached):
        assert assets == ['asset'] and cached == {}
        spool.close()
        return {'asset': {'content': b'late'}}

    read = AsyncMock(side_effect=close_during_read)
    for _ in range(2):
        with pytest.raises(input_spool.SpoolError, match='expired'):
            await spool.read_uploads(['asset'], read)
    read.assert_awaited_once()
    assert input_spool._memory_bytes == before


@pytest.mark.asyncio
async def test_standalone_inputs_need_only_an_owner_and_a_source():
    from langbot_plugin.api.entities.builtin.runner.input import AgentInput, InputAttachment
    from langbot.pkg.agent.runner.run_inputs import RunInputs

    query = SimpleNamespace(message_chain=platform_message.MessageChain([]))
    current = RunInputs(lambda inputs, original, run_id: inputs is current and original is query and run_id == 'live')
    envelope = AgentInput(attachments=[InputAttachment(ref='doc', type='file', content='eA==', path='/private')])
    current.prepare(query, envelope)
    assert not envelope.attachments[0].content and not envelope.attachments[0].path
    assert not current.files(query)['doc'].path
    assert current.bound_assets(query, ['doc']) is None
    try:
        data, _ = await current.read(None, query, 'live', None, 'doc')
        assert data == b'x'
        with pytest.raises(input_spool.SpoolError, match='expired'):
            await current.read(None, query, 'stale', None, 'doc')
        assert not hasattr(query, '_run_context')
    finally:
        current.close()
    assert current.drained.is_set()


@pytest.mark.asyncio
async def test_batch_drains_without_claiming_first_ref_or_charging_successor(monkeypatch):
    from langbot.pkg.plugin import input_attachment_actions

    service = SimpleNamespace()
    entered, resume = asyncio.Event(), asyncio.Event()
    query = SimpleNamespace(message_chain=platform_message.MessageChain([]))
    run = RunContext.start(query, 'old', _CONTEXT)
    run.inputs.grant = InputGrant(None, frozenset({'a', 'b'}))
    session = {'authorization': {'available_apis': {'input_attachments': True, 'input_attachment_batches': True}}}
    monkeypatch.setattr(
        input_attachment_actions, '_validate_agent_run_session', AsyncMock(return_value=(session, None))
    )
    monkeypatch.setattr(input_attachment_actions, '_resolve_action_query', lambda *args: query)
    handler = _Handler()
    handler.ap.artifact_service = service
    input_attachment_actions.register(handler)

    async def load(context, assets, *, max_bytes, cached):
        assert assets == ['b', 'a'] and cached == {}
        entered.set()
        await resume.wait()
        return {key: {'metadata': {'name': key, 'mime_type': 'text/plain'}, 'content': key.encode()} for key in assets}

    service.read_bound_run_inputs = load
    baseline = input_spool._memory_bytes
    action = handler.actions[PluginToRuntimeAction.READ_INPUT_ATTACHMENT]
    task = asyncio.create_task(action({'run_id': 'old', 'refs': ['b', 'a']}))
    await asyncio.wait_for(entered.wait(), 3)
    assert not set(run.inputs._readers).intersection({'a', 'b'})
    run.release()
    assert not run.inputs.drained.is_set()
    successor = RunContext.start(query, 'new', _CONTEXT)
    try:
        resume.set()
        result = await asyncio.wait_for(task, 3)
        assert result.code != 0 and 'expired' in result.message
        assert run.inputs.drained.is_set() and not run.inputs.read_bytes
        assert successor.inputs.spool is None and not successor.inputs.read_bytes
        assert input_spool._memory_bytes == baseline
    finally:
        successor.release()


@pytest.mark.asyncio
async def test_cache_budget_follows_requested_order_across_backends(monkeypatch):
    baseline = input_spool._memory_bytes
    monkeypatch.setattr(input_spool, 'MAX_RUN_MEMORY_BYTES', 1)
    spool = input_spool.RunSpool()
    try:
        returned = {'a': {'content': b'a'}, 'b': {'content': b'b'}}
        assert await spool.read_uploads(['b', 'a', 'b'], AsyncMock(return_value=returned)) == returned
        assert spool._uploads == {'b': b'b'}
        assert input_spool._memory_bytes == baseline + 1
    finally:
        spool.close()
    assert input_spool._memory_bytes == baseline


@pytest.mark.asyncio
async def test_register_pins_each_source_and_rejects_replacement_or_late_append():
    query = SimpleNamespace()
    inputs = run_inputs.RunInputs(lambda *_: True)
    first = platform_message.File(name='report.txt', base64='eA==')
    other = platform_message.File(name='report.txt', base64='eQ==')
    inputs.register(query, {'one': first})
    inputs.register(query, {'one': first, 'two': other})
    with pytest.raises(run_inputs.InputReadError, match='already registered'):
        inputs.register(query, {'one': other})
    assert (await inputs.read(None, query, 'live', None, 'one'))[0] == b'x'
    assert (await inputs.read(None, query, 'live', None, 'two'))[0] == b'y'
    inputs.close()
    assert inputs.drained.is_set() and not inputs.files(query)
    with pytest.raises(input_spool.SpoolError, match='expired'):
        inputs.register(query, {'three': other})


@pytest.mark.asyncio
async def test_standalone_input_can_render_without_an_action_or_box():
    query = SimpleNamespace()
    inputs = run_inputs.RunInputs(lambda *_: True)
    inputs.register(query, {'doc': platform_message.File(name='report.txt', base64='eA==')})
    service = AsyncMock()
    service.create_run_input.return_value = {'id': 'temp', 'name': 'report.txt', 'mime_type': 'text/plain'}
    ap = SimpleNamespace(artifact_service=service)
    try:
        result = await inputs.read_content(ap, query, 'live', _CONTEXT, 'doc')
        assert result[0]['type'] == 'text' and json.loads(result[0]['text'])['text'] == 'x'
        assert not hasattr(query, '_run_context')
        assert inputs.read_bytes == 1 and inputs.content_read_bytes == len(result[0]['text'].encode())
        assert inputs.entries['doc'].materialized == 'temp'
        assert service.create_run_input.await_args.args[0] == _CONTEXT.for_run('live')
    finally:
        inputs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('resolve', [False, True])
async def test_http_file_streams_to_one_spool_without_whole_read(make, monkeypatch, resolve):
    import httpx

    requests = []
    closed = []
    block = b'a' * 65536
    chunks = 161

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(chunks):
                yield block
            yield b'end'

        async def aclose(self):
            closed.append(True)

    def respond(request):
        requests.append(request.url)
        return httpx.Response(200, stream=Body(), headers={'Content-Type': 'text/csv'})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    url = 'https://files.example/input'
    component = platform_message.File(id='remote', name='file.csv', url='' if resolve else url)
    adapter = SimpleNamespace(get_file_url=AsyncMock(return_value=url))
    read, query = make(adapter, component)
    total = len(block) * chunks + 3
    first, last = await asyncio.gather(read(offset=0, length=3), read(offset=total - 3))
    assert first.code == last.code == 0, last.message
    assert first.data['size'] == total and first.data['mime_type'] == 'text/csv'
    assert base64.b64decode(first.data['content']) == b'aaa'
    assert base64.b64decode(last.data['content']) == b'end'
    assert 'size limit' in (await read()).message
    assert requests == [httpx.URL(url)] and closed == [True]
    assert adapter.get_file_url.await_count == int(resolve)
    assert input_spool._instance_bytes == total and run_context(query).inputs.read_bytes == 0


@pytest.mark.asyncio
async def test_distinct_streams_progress_with_shared_quota_and_cancel(make, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    opened = []

    async def source(key):
        opened.append(key)
        yield key.encode()
        if key == 'slow':
            started.set()
            await release.wait()

    monkeypatch.setattr(input_spool, 'MAX_RUN_SPOOL_BYTES', 8)
    read, query = make(SimpleNamespace(open_file_stream=source), platform_message.File(id='slow'))
    query.message_chain.append(platform_message.File(id='fast'))
    stalled = asyncio.create_task(read(offset=0))
    waiting = []
    try:
        await asyncio.wait_for(started.wait(), 2)
        waiting.append(asyncio.create_task(read()))
        await asyncio.sleep(0)
        fast = await asyncio.wait_for(read(ref='att-2', offset=0), 2)
        assert base64.b64decode(fast.data['content']) == b'fast'
        assert input_spool._instance_bytes == 8
    finally:
        for task in [stalled, *waiting]:
            task.cancel()
        await asyncio.gather(stalled, *waiting, return_exceptions=True)
    assert input_spool._instance_bytes == 4
    assert (await read(ref='att-2', offset=0)).code == 0
    assert opened == ['slow', 'fast']


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['declared', 'actual', 'decoded', 'cancel'])
async def test_http_chunk_failures_leave_no_snapshot_or_reservation(make, monkeypatch, failure):
    import gzip

    import httpx

    limit = 65536
    monkeypatch.setattr(input_spool, 'MAX_SPOOLED_ATTACHMENT_BYTES', limit)
    pending = asyncio.Event()
    closed = []
    requests = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            if failure == 'decoded':
                yield gzip.compress(b'a' * (limit + 1))
                return
            yield b'b' * limit
            if failure == 'cancel':
                pending.set()
                await asyncio.Event().wait()
            yield b'!'

        async def aclose(self):
            closed.append(True)

    def respond(request):
        requests.append(request.url)
        if len(requests) > 1:
            return httpx.Response(200, content=b'retried')
        headers = {'Content-Length': str(limit + 1)} if failure == 'declared' else {}
        if failure == 'decoded':
            headers['Content-Encoding'] = 'gzip'
        return httpx.Response(200, stream=Body(), headers=headers)

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    read, query = make(component=platform_message.File(url='https://files.example/doc?private=test'))
    task = asyncio.create_task(read(offset=0, length=1))
    if failure == 'cancel':
        await asyncio.wait_for(pending.wait(), 3)
        assert not task.done() and input_spool._instance_bytes == limit
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        response = await task
        assert response.code != 0 and 'private' not in response.message
    assert closed and input_spool._instance_bytes == 0
    assert run_context(query).inputs.entries['att-1'].snapshot is None
    result = await read(offset=0)
    assert base64.b64decode(result.data['content']) == b'retried' and len(requests) == 2


@pytest.mark.asyncio
async def test_local_chunk_retains_original_ceiling_and_copies_bounded_blocks(make, tmp_path, monkeypatch):
    source = tmp_path / 'data.bin'
    source.write_bytes(b'x' * 65536 + b'tail')
    read, _ = make(component=platform_message.File(path=str(source)))
    writes = []
    reserve = input_spool.RunSpool._reserve

    def record(self, size, amount):
        writes.append(amount)
        reserve(self, size, amount)

    monkeypatch.setattr(input_spool.RunSpool, '_reserve', record)
    monkeypatch.setattr(input_spool.input_media, 'MAX_ATTACHMENT_BYTES', 65536)
    assert (await read(offset=0)).code != 0
    assert writes == []
    monkeypatch.setattr(input_spool.input_media, 'MAX_ATTACHMENT_BYTES', 65540)
    result = await read(offset=65536)
    assert base64.b64decode(result.data['content']) == b'tail'
    assert writes == [65536, 4]
    source.unlink()
    assert (await read()).data['size'] == 65540


@pytest.mark.asyncio
@pytest.mark.parametrize('expire', [True, False])
async def test_pending_chunk_retry_rechecks_owner_and_has_only_one_producer(expire):
    live = True
    release = asyncio.Event()
    attempts = []

    async def stream(key):
        attempts.append(key)
        if len(attempts) == 1:
            yield b'partial'
            await release.wait()
            raise OSError('interrupted')
        yield b'complete'

    query = SimpleNamespace(adapter=SimpleNamespace(open_file_stream=stream))
    inputs = run_inputs.RunInputs(lambda *_: live)
    inputs.register(query, {'ref': platform_message.File(id='file')})
    tasks = [asyncio.create_task(inputs.read(None, query, 'run', None, 'ref', offset=0)) for _ in range(3)]
    try:
        async with asyncio.timeout(3):
            while inputs._readers['ref'] != 3 or input_spool._instance_bytes != 7:
                await asyncio.sleep(0.001)
            live = not expire
            release.set()
            first, *followers = await asyncio.gather(*tasks, return_exceptions=True)
        assert isinstance(first, input_spool.SpoolError)
        if expire:
            assert all(isinstance(item, input_spool.SpoolError) and 'expired' in str(item) for item in followers)
            assert attempts == ['file']
        else:
            assert [item[0] for item in followers] == [b'complete', b'complete']
            assert attempts == ['file', 'file']
    finally:
        inputs.close()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.wait_for(inputs.drained.wait(), 3)
    assert input_spool._instance_bytes == 0
