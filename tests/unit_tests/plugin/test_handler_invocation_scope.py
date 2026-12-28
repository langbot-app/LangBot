"""Exercise nested installation routing through real Core/SDK wire envelopes."""

from __future__ import annotations

import asyncio
import json

import pytest
from langbot_plugin.entities.io.actions.enums import LangBotToRuntimeAction
from langbot_plugin.entities.io.resp import ActionResponse
from langbot_plugin.runtime.io import handler as sdk_handler

from tests.unit_tests.plugin.test_handler_tenancy import RecordingConnection, make_handler

pytestmark = pytest.mark.usefixtures('installed_legacy_plugin')


class ReplyingConnection(RecordingConnection):
    """Replace only the transport, retaining serialization and response routing."""

    async def send(self, message: str) -> None:
        await super().send(message)
        request = json.loads(message)
        if 'action' in request:
            response = ActionResponse.success({'elements': []})
            response.seq_id = request['seq_id']
            await self.handler._route_response(response.seq_id, response.model_dump())

    @property
    def requests(self):
        return [request for message in self.sent if 'action' in (request := json.loads(message))]


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.setattr(sdk_handler, 'FILE_CHUNK_LENGTH', 4)
    runtime_handler, app, binding_a = make_handler()
    connection = ReplyingConnection()
    connection.handler = runtime_handler
    runtime_handler.conn = connection
    binding_b = binding_a.model_copy(
        update={
            'installation_uuid': '00000000-0000-4000-8000-000000000002',
            'runtime_revision': 2,
            'artifact_digest': 'b' * 64,
        }
    )
    return runtime_handler, app, connection, binding_a, binding_b




@pytest.mark.asyncio
async def test_explicit_argument_overrides_scope_and_inbound_falls_back(bridge):
    runtime_handler, _, connection, binding_a, binding_b = bridge
    token = runtime_handler._current_action_context.set(binding_a)
    try:
        with runtime_handler.installation_scope(binding_b):
            await runtime_handler.call_action(
                LangBotToRuntimeAction.LIST_KNOWLEDGE_ENGINES, {}, action_context=binding_a.model_dump()
            )
        await runtime_handler.list_knowledge_engines()
    finally:
        runtime_handler._current_action_context.reset(token)
    assert [request['context'] for request in connection.requests] == [binding_a.model_dump()] * 2
    assert runtime_handler.resolve_outbound_action_context(None) is None


@pytest.mark.asyncio
async def test_explicit_none_scope_clears_inbound_and_restores_outer_scope(bridge):
    runtime_handler, _, connection, binding_a, binding_b = bridge
    token = runtime_handler._current_action_context.set(binding_a)
    try:
        with runtime_handler.installation_scope(binding_b):
            await runtime_handler.ping()
            await runtime_handler.list_knowledge_engines()
        await runtime_handler.list_knowledge_engines()
    finally:
        runtime_handler._current_action_context.reset(token)
    assert [request.get('context') for request in connection.requests] == [
        None,
        binding_b.model_dump(),
        binding_a.model_dump(),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [RuntimeError, asyncio.CancelledError])
async def test_scope_restores_after_exception_or_cancellation(bridge, failure):
    runtime_handler, _, connection, binding_a, binding_b = bridge
    with runtime_handler.installation_scope(binding_a):
        with pytest.raises(failure):
            with runtime_handler.installation_scope(binding_b):
                await runtime_handler.list_knowledge_engines()
                raise failure()
        await runtime_handler.list_knowledge_engines()
    await runtime_handler.list_knowledge_engines()
    assert [request.get('context') for request in connection.requests] == [
        binding_b.model_dump(),
        binding_a.model_dump(),
        None,
    ]


@pytest.mark.asyncio
async def test_concurrent_nested_scopes_do_not_leak_on_task_cancellation(bridge):
    runtime_handler, _, connection, binding_a, binding_b = bridge
    entered = asyncio.Event()
    release = asyncio.Event()

    async def cancelled_invocation():
        with runtime_handler.installation_scope(binding_b):
            await runtime_handler.list_knowledge_engines()
            entered.set()
            await release.wait()

    token = runtime_handler._current_action_context.set(binding_a)
    task = asyncio.create_task(cancelled_invocation())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        with runtime_handler.installation_scope(None):
            await runtime_handler.list_knowledge_engines()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await runtime_handler.list_knowledge_engines()
    finally:
        runtime_handler._current_action_context.reset(token)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert [request.get('context') for request in connection.requests] == [
        binding_b.model_dump(),
        None,
        binding_a.model_dump(),
    ]
    assert runtime_handler.resolve_outbound_action_context(None) is None
