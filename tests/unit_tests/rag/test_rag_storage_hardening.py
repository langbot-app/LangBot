"""Deterministic regression tests for RAG storage hardening."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.rag.knowledge.kbmgr import RuntimeKnowledgeBase
from langbot.pkg.storage.providers.localstorage import LocalStorageProvider
from langbot.pkg.storage.providers.s3storage import S3StorageProvider


CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
)


def _storage_app() -> SimpleNamespace:
    return SimpleNamespace(logger=Mock())


@pytest.mark.asyncio
async def test_local_provider_cannot_delete_storage_root(tmp_path, monkeypatch):
    storage_root = tmp_path / 'storage'
    monkeypatch.setattr(
        'langbot.pkg.storage.providers.localstorage.LOCAL_STORAGE_PATH',
        str(storage_root),
    )
    provider = LocalStorageProvider(_storage_app())
    await provider.save('tenant/document.txt', b'content')

    with pytest.raises(ValueError):
        await provider.delete_dir_recursive('.')

    assert (storage_root / 'tenant' / 'document.txt').read_bytes() == b'content'


@pytest.mark.asyncio
async def test_local_provider_rejects_symlinked_path_outside_root(tmp_path, monkeypatch):
    storage_root = tmp_path / 'storage'
    outside_root = tmp_path / 'outside'
    outside_root.mkdir()
    monkeypatch.setattr(
        'langbot.pkg.storage.providers.localstorage.LOCAL_STORAGE_PATH',
        str(storage_root),
    )
    provider = LocalStorageProvider(_storage_app())
    (storage_root / 'tenant').symlink_to(outside_root, target_is_directory=True)

    with pytest.raises(ValueError):
        await provider.save('tenant/document.txt', b'content')

    assert not (outside_root / 'document.txt').exists()


@pytest.mark.asyncio
async def test_local_write_completes_before_cancellation_is_propagated(tmp_path, monkeypatch):
    monkeypatch.setattr(
        'langbot.pkg.storage.providers.localstorage.LOCAL_STORAGE_PATH',
        str(tmp_path / 'storage'),
    )
    started = threading.Event()
    release = threading.Event()

    def blocked_write(_path: str, _value: bytes) -> None:
        started.set()
        release.wait(timeout=2)

    monkeypatch.setattr('langbot.pkg.storage.providers.localstorage._write_file', blocked_write)
    provider = LocalStorageProvider(_storage_app())
    task = asyncio.create_task(provider.save('tenant/document.txt', b'content'))
    assert await asyncio.to_thread(started.wait, 1)

    task.cancel()
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_cancel_before_claim_does_not_mark_a_pending_file_interrupted():
    entered = asyncio.Event()

    async def block_before_claim(_context):
        entered.set()
        await asyncio.Event().wait()

    runtime = object.__new__(RuntimeKnowledgeBase)
    runtime.execution_context = CONTEXT
    runtime.knowledge_base_entity = SimpleNamespace(
        uuid='kb-a',
        workspace_uuid=CONTEXT.workspace_uuid,
        knowledge_engine_plugin_id='author/engine',
    )
    runtime.ap = SimpleNamespace(logger=Mock())
    runtime._ingestion_tasks = {}
    runtime.ingestion_admission_lock = asyncio.Lock()
    runtime._assert_execution_context = AsyncMock(side_effect=block_before_claim)
    runtime._set_file_status = AsyncMock()
    file = SimpleNamespace(uuid='file-a', file_name='upload.txt', artifact_id=None)

    task = asyncio.create_task(runtime._store_file_task(CONTEXT, file, Mock()))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    runtime._set_file_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_rag_plugin_failure_log_omits_exception_details():
    secret = 'provider-token-secret'
    app = SimpleNamespace(
        logger=Mock(),
        plugin_connector=SimpleNamespace(
            call_rag_ingest=AsyncMock(side_effect=RuntimeError(secret)),
        ),
    )
    runtime = object.__new__(RuntimeKnowledgeBase)
    runtime.ap = app
    runtime.knowledge_base_entity = SimpleNamespace(
        uuid='kb-a',
        workspace_uuid=CONTEXT.workspace_uuid,
        knowledge_engine_plugin_id='author/engine',
        collection_id='collection-a',
        creation_settings={},
    )
    runtime._assert_execution_context = AsyncMock()
    runtime._require_plugin_runtime_context = AsyncMock()

    with pytest.raises(RuntimeError, match=secret):
        await runtime._ingest_document(CONTEXT, {'filename': 'document.txt'}, 'document.txt')

    logged = ' '.join(str(part) for call in app.logger.error.call_args_list for part in call.args)
    assert secret not in logged


@pytest.mark.asyncio
@pytest.mark.parametrize('key', ['', '.', 'bad\x00key'])
async def test_local_provider_rejects_empty_directory_and_nul_keys(tmp_path, monkeypatch, key):
    monkeypatch.setattr(
        'langbot.pkg.storage.providers.localstorage.LOCAL_STORAGE_PATH',
        str(tmp_path / 'storage'),
    )
    provider = LocalStorageProvider(_storage_app())

    with pytest.raises(ValueError):
        await provider.exists(key)


def test_s3_directory_delete_reports_partial_batch_failure():
    class FailingClient:
        def get_paginator(self, _name):
            return SimpleNamespace(
                paginate=lambda **_kwargs: [{'Contents': [{'Key': 'tenant/file'}]}],
            )

        def delete_objects(self, **_kwargs):
            return {'Errors': [{'Key': 'tenant/file', 'Code': 'AccessDenied'}]}

    provider = S3StorageProvider(_storage_app())
    provider.s3_client = FailingClient()
    provider.bucket_name = 'bucket'

    with pytest.raises(RuntimeError, match='1 object'):
        provider._delete_dir_recursive_sync('tenant')


@pytest.mark.asyncio
async def test_s3_failure_logs_do_not_include_exception_details():
    secret = 'access-key-secret'

    class FailingClient:
        def put_object(self, **_kwargs):
            raise RuntimeError(secret)

    app = _storage_app()
    provider = S3StorageProvider(app)
    provider.s3_client = FailingClient()
    provider.bucket_name = 'bucket'

    with pytest.raises(RuntimeError, match=secret):
        await provider.save('tenant/file', b'content')

    logged = ' '.join(str(part) for call in app.logger.error.call_args_list for part in call.args)
    assert secret not in logged
