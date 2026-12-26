"""Behavioral and edge-case coverage for the Wave 62 performance changes."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot_plugin.api.entities.builtin.provider.message import MessageChunk

from langbot.pkg.api.http.service.assistant import AssistantError, AssistantService
from langbot.pkg.storage import artifacts as artifacts_module
from langbot.pkg.storage.artifacts import ArtifactError, ArtifactService


def _artifact_id(number: int) -> str:
    return f'art_{number:032x}'


class _RowsResult:
    def __init__(self, rows=(), *, rowcount=0):
        self._rows = list(rows)
        self.rowcount = rowcount

    def mappings(self):
        return self

    def scalars(self):
        return self

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar_one(self):
        return self._rows[0] if self._rows else True


def _artifact_row(artifact_id: str, **updates):
    row = {
        'id': artifact_id,
        'owner_type': 'account',
        'owner_id': 'test-user',
        'manager_type': None,
        'manager_id': None,
        'source_version_id': None,
        'source_revision': None,
        'deleted_at': None,
        'expires_at': None,
        'name': 'fixture.bin',
        'mime_type': 'application/octet-stream',
        'size': 1,
        'digest': 'a' * 64,
        'created_at': dt.datetime.now(),
    }
    row.update(updates)
    return row


@pytest.mark.asyncio
async def test_assistant_stream_size_accounting_matches_json_for_cumulative_chunks():
    chunks = [
        MessageChunk(role='assistant', content='quote \\"', all_content='quote \\"'),
        MessageChunk(role='assistant', content=' and emoji', all_content='quote \\" and emoji', is_final=True),
    ]

    async def stream(**_kwargs):
        for chunk in chunks:
            yield chunk

    service = AssistantService(SimpleNamespace())
    model = SimpleNamespace(provider=SimpleNamespace(invoke_llm_stream=stream))
    result = await service._invoke(model, {}, lambda _event: _noop())

    assert result.content == 'quote \\" and emoji'
    assert result.role == 'assistant'


@pytest.mark.asyncio
async def test_assistant_stream_size_limit_still_rejects_one_oversized_chunk():
    async def stream(**_kwargs):
        yield MessageChunk(role='assistant', content='x' * 128001, is_final=True)

    service = AssistantService(SimpleNamespace())
    model = SimpleNamespace(provider=SimpleNamespace(invoke_llm_stream=stream))
    with pytest.raises(AssistantError, match='response_too_large'):
        await service._invoke(model, {}, lambda _event: _noop())


@pytest.mark.asyncio
async def test_artifact_batch_rows_preserve_scope_owner_and_missing_errors(monkeypatch):
    service = ArtifactService(SimpleNamespace())
    context = SimpleNamespace(workspace_uuid='workspace')
    first, second = _artifact_id(1), _artifact_id(2)
    uow = SimpleNamespace(
        execute=AsyncMock(
            return_value=_RowsResult(
                [
                    _artifact_row(first),
                    _artifact_row(second),
                ]
            )
        )
    )
    lock = AsyncMock()
    monkeypatch.setattr(artifacts_module, 'lock_rows_for_write', lock)

    rows = await service._rows(uow, context, [first, second], ('account', 'test-user'), lock=True)

    assert list(rows) == [first, second]
    lock.assert_awaited_once()
    uow.execute.assert_awaited_once()

    uow.execute.reset_mock()
    uow.execute.return_value = _RowsResult([_artifact_row(first)])
    with pytest.raises(FileNotFoundError, match='Resource not found'):
        await service._rows(uow, context, [first, second], ('account', 'test-user'))


@pytest.mark.asyncio
async def test_artifact_batch_rows_reject_expired_and_deleted_rows():
    service = ArtifactService(SimpleNamespace())
    context = SimpleNamespace(workspace_uuid='workspace')
    artifact_id = _artifact_id(3)

    for updates, error in (
        ({'deleted_at': object()}, FileNotFoundError),
        ({'expires_at': dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)}, ArtifactError),
    ):
        uow = SimpleNamespace(execute=AsyncMock(return_value=_RowsResult([_artifact_row(artifact_id, **updates)])))
        with pytest.raises(error):
            await service._rows(uow, context, [artifact_id], ('account', 'test-user'))


@pytest.mark.asyncio
async def test_bind_run_inputs_checks_the_lease_once_and_reuses_existing_pins(monkeypatch):
    application = SimpleNamespace(persistence_mgr=SimpleNamespace(tenant_uow=Mock()))
    service = ArtifactService(application)
    service._authorize = AsyncMock(return_value=('account', 'test-user'))
    service._run_owner = lambda _context: ('run', 'run-1')
    lock = AsyncMock()
    monkeypatch.setattr(artifacts_module, 'lock_rows_for_write', lock)
    first, second = _artifact_id(10), _artifact_id(11)
    rows = [
        _artifact_row(first, run_live=True, already_bound=True),
        _artifact_row(second, run_live=True, already_bound=False),
    ]
    transaction = AsyncMock()
    application.persistence_mgr.tenant_uow.return_value = transaction
    execute = transaction.__aenter__.return_value.execute
    execute.side_effect = [_RowsResult(rows), _RowsResult()]
    context = SimpleNamespace(instance_uuid='instance', workspace_uuid='workspace', placement_generation=1)
    await service.bind_run_inputs(context, context, [second, first])

    lock.assert_awaited_once()
    read, insert = [call.args[0] for call in execute.await_args_list]
    assert {'run_live', 'already_bound'} <= set(read.selected_columns.keys())
    assert insert.is_insert
    assert set(insert.compile().params.values()) == {'workspace', second, 'run_input', 'run-1'}

    rows[1]['run_live'] = False
    execute.reset_mock()
    execute.side_effect = [_RowsResult(rows)]
    with pytest.raises(PermissionError, match='active run lease'):
        await service.bind_run_inputs(context, context, [second, first])
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_commit_run_outputs_preserves_caller_order_after_batch_load():
    first, second = _artifact_id(20), _artifact_id(21)
    rows = {
        first: _artifact_row(first, owner_type='run_output', owner_id='run-1'),
        second: _artifact_row(second, owner_type='run_output', owner_id='run-1'),
    }
    manager_context = SimpleNamespace(instance_uuid='instance', workspace_uuid='workspace', placement_generation=1)
    application = SimpleNamespace(
        persistence_mgr=SimpleNamespace(tenant_write_uow=Mock()),
        storage_mgr=SimpleNamespace(content_store=SimpleNamespace(_validate=AsyncMock())),
        artifact_publication_service=SimpleNamespace(manager_for_commit=AsyncMock(return_value=manager_context)),
    )
    service = ArtifactService(application)
    service._authorize = AsyncMock(return_value=('account', 'test-user'))
    service._authorize_run = AsyncMock(return_value='run-1')
    service._rows = AsyncMock(return_value=rows)
    service._require_run_lease = AsyncMock()

    class Uow:
        def __init__(self):
            self.session = SimpleNamespace(scalar=AsyncMock(return_value=True))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, _statement):
            return _RowsResult()

    application.persistence_mgr.tenant_write_uow.return_value = Uow()
    context = SimpleNamespace(instance_uuid='instance', workspace_uuid='workspace', placement_generation=1)
    result = await service.commit_run_outputs(context, [second, first])

    assert [item['id'] for item in result] == [second, first]
    service._rows.assert_awaited_once()


@pytest.mark.asyncio
async def test_expire_run_outputs_empty_batch_is_a_noop():
    manager = SimpleNamespace(tenant_uow=Mock())
    service = ArtifactService(
        SimpleNamespace(
            persistence_mgr=manager,
            storage_mgr=SimpleNamespace(content_store=SimpleNamespace(_validate=AsyncMock())),
        )
    )
    service._run_owner = lambda _context: ('run', 'run-1')
    context = SimpleNamespace(workspace_uuid='workspace')

    class EmptyUow:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, _statement):
            return _RowsResult()

    manager.tenant_uow.return_value = EmptyUow()
    assert await service.expire_run_outputs(context) == 0


@pytest.mark.asyncio
async def test_assistant_stream_keeps_cached_overhead_for_repeated_resp_message_id_and_exact_call_size(monkeypatch):
    import json

    from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, ToolCall

    from langbot.pkg.api.http.service import assistant as assistant_module

    dumps_calls = 0
    real_dumps = json.dumps

    def counting_dumps(obj, *args, **kwargs):
        nonlocal dumps_calls
        if isinstance(obj, dict) and 'role' in obj and 'content' in obj:
            dumps_calls += 1
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(assistant_module.json, 'dumps', counting_dumps)

    tool_call = ToolCall(id='call-1', type='function', function=FunctionCall(name='ping', arguments='{"x":1}'))
    chunks = [
        MessageChunk(role='assistant', content='a', resp_message_id='msg-1', tool_calls=[tool_call]),
        MessageChunk(role='assistant', content='b', resp_message_id='msg-1'),
        MessageChunk(role='assistant', content='c', resp_message_id='msg-1', is_final=True),
    ]

    async def stream(**_kwargs):
        for chunk in chunks:
            yield chunk

    service = AssistantService(SimpleNamespace())
    model = SimpleNamespace(provider=SimpleNamespace(invoke_llm_stream=stream))
    result = await service._invoke(model, {}, lambda _event: _noop())

    assert result.content == 'abc'
    assert dumps_calls == 1

    # Verify exact boundary without +2 overcount on non-empty calls.
    expected_msg = {'role': 'assistant', 'content': 'abc', 'resp_message_id': 'msg-1'}
    expected_calls = {'call-1': tool_call.model_dump(mode='json')}
    exact_limit = len(real_dumps(expected_msg, ensure_ascii=False)) + len(real_dumps(expected_calls))
    monkeypatch.setattr(assistant_module, '_RESPONSE_SIZE_LIMIT', exact_limit)
    result = await service._invoke(model, {}, lambda _event: _noop())
    assert result.content == 'abc'

    monkeypatch.setattr(assistant_module, '_RESPONSE_SIZE_LIMIT', exact_limit - 1)
    with pytest.raises(AssistantError, match='response_too_large'):
        await service._invoke(model, {}, lambda _event: _noop())


@pytest.mark.asyncio
async def test_expire_run_outputs_chunks_large_candidate_batches(monkeypatch):
    ids = [_artifact_id(i) for i in range(1, 502)]
    manager = SimpleNamespace(tenant_uow=Mock())
    service = ArtifactService(
        SimpleNamespace(
            persistence_mgr=manager,
            storage_mgr=SimpleNamespace(content_store=SimpleNamespace(_validate=AsyncMock())),
        )
    )
    service._run_owner = lambda _context: ('run', 'run-1')
    lock = AsyncMock()
    monkeypatch.setattr(artifacts_module, 'lock_rows_for_write', lock)
    context = SimpleNamespace(workspace_uuid='workspace')

    phase = {'n': 0}
    update_calls = []

    class ChunkedUow:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, statement):
            phase['n'] += 1
            if phase['n'] == 1:
                return _RowsResult(ids)
            update_calls.append(statement)
            return _RowsResult(rowcount=500 if len(update_calls) == 1 else 1)

    manager.tenant_uow.return_value = ChunkedUow()
    assert await service.expire_run_outputs(context) == 501
    assert len(update_calls) == 2
    assert lock.await_count == 2


async def _noop():
    return None
