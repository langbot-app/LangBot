"""The Runner action and Box import share bytes, never target-session authority."""

import asyncio
import base64
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.platform.message import File
from langbot_plugin.api.entities.builtin.runner.resources import AgentResources
from langbot_plugin.box.errors import BoxSessionNotFoundError, BoxValidationError
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction

from langbot.pkg.agent.runner.run_inputs import InputGrant
from langbot.pkg.agent.runner import input_media
from langbot.pkg.agent.runner.session_registry import AgentRunSessionRegistry
from langbot.pkg.agent.runner.run_context import run_context
from langbot.pkg.box.runner import RunnerBoxService
from langbot.pkg.plugin import agent_run_support, input_attachment_actions
from tests.unit_tests.agent.test_input_spool import _Handler
from tests.unit_tests.box.test_box_binding_concurrency import siblings  # noqa: F401
from tests.utils.box import BOX_ACTION_CONTEXT, BOX_CONTEXT

_BODY = b'first version'


class _Source:
    def __init__(self):
        self.data = _BODY
        self.attempts = 0
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()

    async def open_file_stream(self, key):
        assert key == 'platform-id'
        self.attempts += 1
        self.started.set()
        await self.resume.wait()
        if self.data is None:
            raise FileNotFoundError('Expired platform source')
        yield self.data


@pytest.fixture
async def shared(siblings, monkeypatch, request):  # noqa: F811
    service, _, _, query, _ = siblings
    source = _Source()
    object.__setattr__(query, 'adapter', source)
    object.__setattr__(query, '_execution_context', BOX_CONTEXT)
    state = run_context(query)
    run_id = state.box.binding.run_id
    if getattr(request, 'param', None) == 'asset':
        state.inputs.grant = InputGrant(None, frozenset({'att-1'}))
    state.inputs.register(query, {'att-1': File(name='input.txt', id='platform-id')})
    upload = service.client.upload_file = AsyncMock()
    runner = RunnerBoxService(service)
    registry = AgentRunSessionRegistry()
    monkeypatch.setattr(agent_run_support, 'get_session_registry', lambda: registry)
    await registry.register(
        run_id=run_id,
        runner_id='plugin:test/runner/default',
        query_id=query.query_id,
        plugin_identity='test/runner',
        resources=AgentResources().model_dump(mode='json'),
        available_apis={'input_attachments': True, 'box': True},
        execution_query=query,
        workspace_id=BOX_CONTEXT.workspace_uuid,
    )
    handler = _Handler()
    handler.ap = service.ap
    handler._require_plugin_action_context = AsyncMock(return_value=(BOX_ACTION_CONTEXT, None))
    input_attachment_actions.register(handler)
    raw = handler.actions[PluginToRuntimeAction.READ_INPUT_ATTACHMENT]

    async def consume(kind):
        if kind == 'box':
            result = await runner.import_attachments(query, ['att-1'])
            assert result['items'][0]['path'] == upload.await_args.args[1]
            return upload.await_args.args[2]
        request = {'run_id': run_id, 'caller_plugin_identity': 'test/runner', 'ref': 'att-1'}
        if kind == 'chunk':
            request.update(offset=2, length=3)
        response = await raw(request)
        assert response.code == 0, response.message
        return base64.b64decode(response.data['content'], validate=True)

    try:
        yield SimpleNamespace(service=service, query=query, state=state, source=source, upload=upload, consume=consume)
    finally:
        state.release()
        await registry.unregister(run_id)


@pytest.mark.parametrize('first', ['box', 'whole', 'chunk'])
async def test_box_and_runner_use_first_complete_version_in_either_order(shared, first, monkeypatch):
    x = shared
    monkeypatch.setattr(input_media, 'MAX_RUN_READ_BYTES', len(_BODY))
    expected = {'box': _BODY, 'whole': _BODY, 'chunk': _BODY[2:5]}
    assert x.source.attempts == 0
    assert await x.consume(first) == expected.pop(first)
    x.source.data = b'other version'
    for kind, value in expected.items():
        assert await x.consume(kind) == value
    assert x.source.attempts == x.upload.await_count == 1
    assert x.state.inputs.read_bytes == len(_BODY)


@pytest.mark.parametrize('first, second', [('chunk', 'box'), ('box', 'chunk')])
async def test_cancelled_first_reader_leaves_acquisition_for_waiter(shared, first, second):
    x = shared
    x.source.resume.clear()
    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as group:
            leader = group.create_task(x.consume(first))
            await x.source.started.wait()
            waiter = group.create_task(x.consume(second))
            await asyncio.sleep(0)
            leader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await leader
            x.source.resume.set()
    assert waiter.result() == (_BODY if second == 'box' else _BODY[2:5])
    assert x.upload.await_count == int(second == 'box')
    assert x.source.attempts == 1


@pytest.mark.parametrize('close', [False, True])
async def test_target_fence_after_waiting_for_snapshot(shared, close):
    x = shared
    binding = x.state.box.binding
    x.source.resume.clear()
    async with asyncio.timeout(5):
        pending = asyncio.create_task(x.consume('box'))
        await x.source.started.wait()
        if close:
            x.state.close()
        else:
            binding.handle = replace(binding.handle, generation='unrelated')
        x.source.resume.set()
        with pytest.raises(BoxValidationError if close else BoxSessionNotFoundError):
            await pending
    x.upload.assert_not_awaited()
    assert not binding.imported
    if not close:
        assert await x.consume('whole') == _BODY
        assert x.source.attempts == 1


async def test_retry_fetch_failure_but_reuse_bytes_after_upload_failure(shared):
    x = shared
    x.source.data = None
    with pytest.raises(BoxValidationError):
        await x.consume('box')
    x.upload.assert_not_awaited()
    x.source.data = _BODY
    x.service._transfers.cleanup_file_batch = AsyncMock()
    x.upload.side_effect = OSError('upload rejected')
    with pytest.raises(OSError, match='upload rejected'):
        await x.consume('box')
    assert not x.state.box.binding.imported
    x.source.data = None
    x.upload.side_effect = None
    assert await x.consume('box') == _BODY
    assert x.source.attempts == x.upload.await_count == 2


async def test_timeout_recovery_uses_original_bytes_on_confirmed_successor(shared):
    x = shared
    assert await x.consume('box') == _BODY
    original = x.state.box.binding.session_generation
    assert (await x.service.execute_tool({'command': 'slow'}, x.query))['status'] == 'timed_out'
    x.source.data = b'other version'
    assert (await x.service.execute_tool({'command': 'next'}, x.query))['ok']
    successor = x.state.box.binding.session_generation
    assert successor != original
    assert x.source.attempts == 1
    assert [call.kwargs['expected_session_generation'] for call in x.upload.await_args_list] == [original, successor]
    assert [call.args[2] for call in x.upload.await_args_list] == [_BODY, _BODY]


async def test_runner_snapshot_does_not_bypass_box_transfer_limit(shared, monkeypatch):
    x = shared
    assert await x.consume('chunk') == _BODY[2:5]
    monkeypatch.setattr(type(x.service), 'ATTACHMENT_MAX_BYTES', len(_BODY) - 1)
    with pytest.raises(BoxValidationError):
        await x.consume('box')
    x.upload.assert_not_awaited()
    assert not x.state.box.binding.imported
    assert x.source.attempts == 1


@pytest.mark.parametrize('shared', ['asset'], indirect=True)
async def test_revoked_bound_input_cannot_be_imported_from_a_cached_runner_read(shared):
    x = shared
    read = AsyncMock(
        side_effect=[
            {
                'att-1': {
                    'content': _BODY,
                    'metadata': {'name': 'input.txt', 'mime_type': 'text/plain', 'size': len(_BODY)},
                }
            },
            FileNotFoundError('Input binding expired'),
        ]
    )
    x.service.ap.artifact_service = SimpleNamespace(read_bound_run_inputs=read)
    assert await x.consume('whole') == _BODY
    with pytest.raises(FileNotFoundError):
        await x.consume('box')
    assert read.await_count == 2
    x.upload.assert_not_awaited()
    assert x.source.attempts == 0


async def test_upload_does_not_hold_input_lock_or_publish_after_close(shared):
    x = shared

    async def before_upload_ack(*args, **kwargs):
        # A Runner read can finish while the Runtime still owes its upload receipt.
        assert await asyncio.wait_for(x.consume('whole'), timeout=3) == _BODY
        x.state.close()

    x.upload.side_effect = before_upload_ack
    with pytest.raises(BoxValidationError):
        await x.consume('box')
    x.upload.assert_awaited_once()
    assert not x.state.box.binding.imported
    assert x.source.attempts == 1
