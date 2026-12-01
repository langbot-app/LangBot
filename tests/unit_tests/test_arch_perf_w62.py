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
async def test_bind_run_inputs_checks_the_lease_once_and_reuses_existing_pins():
    application = SimpleNamespace(
        persistence_mgr=SimpleNamespace(tenant_uow=Mock()),
        storage_mgr=SimpleNamespace(content_store=SimpleNamespace(_validate=AsyncMock())),
    )
    service = ArtifactService(application)
    service._authorize = AsyncMock(return_value=('account', 'test-user'))
    service._run_owner = lambda _context: ('run', 'run-1')
    first, second = _artifact_id(10), _artifact_id(11)
    service._rows = AsyncMock(
        return_value={
            first: _artifact_row(first),
            second: _artifact_row(second),
        }
    )

    class Uow:
        def __init__(self):
            self.calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, _statement):
            self.calls += 1
            if self.calls == 1:
                return _RowsResult([True])
            if self.calls == 2:
                return _RowsResult([first])
            return _RowsResult()

    uow = Uow()
    application.persistence_mgr.tenant_uow.return_value = uow
    context = SimpleNamespace(
        instance_uuid='instance', workspace_uuid='workspace', placement_generation=1
    )
    await service.bind_run_inputs(context, context, [second, first])

    service._rows.assert_awaited_once()
    assert uow.calls == 3


@pytest.mark.asyncio
async def test_commit_run_outputs_preserves_caller_order_after_batch_load():
    first, second = _artifact_id(20), _artifact_id(21)
    rows = {
        first: _artifact_row(first, owner_type='run_output', owner_id='run-1'),
        second: _artifact_row(second, owner_type='run_output', owner_id='run-1'),
    }
    manager_context = SimpleNamespace(
        instance_uuid='instance', workspace_uuid='workspace', placement_generation=1
    )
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
    context = SimpleNamespace(
        instance_uuid='instance', workspace_uuid='workspace', placement_generation=1
    )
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


async def _noop():
    return None

