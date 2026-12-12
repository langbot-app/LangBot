"""Unit tests for RuntimeKnowledgeBase file storage behavior."""

from __future__ import annotations

import contextvars
import io
import random
import uuid
import zipfile
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.core.taskmgr import TaskCapacityError
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase
from langbot.pkg.rag.knowledge.kbmgr import RuntimeKnowledgeBase
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.storage.mgr import StorageMgr
from langbot.pkg.storage.providers import localstorage
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


WORKSPACE_A = '00000000-0000-0000-0000-00000000000a'
CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid=WORKSPACE_A,
    placement_generation=2,
)


def _upload_key(logical_key: str, *, context: ExecutionContext = CONTEXT) -> str:
    return StorageMgr.scoped_object_key(
        context,
        owner_type='upload_document',
        owner='account:test',
        key=logical_key,
    )


def _make_zip_bytes(entries: dict[str, bytes], *, compression: int = zipfile.ZIP_STORED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=compression) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
        zf.mkdir('emptydir')
    return buffer.getvalue()


def _make_app() -> Mock:
    app = Mock()
    app.logger = Mock()
    app.task_mgr = Mock()
    storage_mgr = StorageMgr(app)
    storage_mgr.storage_provider = Mock()
    storage_mgr.storage_provider.exists = AsyncMock(return_value=True)
    storage_mgr.storage_provider.load = AsyncMock()
    storage_mgr.storage_provider.load_bounded = AsyncMock()
    storage_mgr.storage_provider.save = AsyncMock()
    storage_mgr.storage_provider.size = AsyncMock(return_value=123)
    storage_mgr.storage_provider.delete = AsyncMock()
    app.storage_mgr = storage_mgr
    app.persistence_mgr = Mock()
    app.persistence_mgr.execute_async = AsyncMock(return_value=SimpleNamespace(rowcount=1))

    @asynccontextmanager
    async def tenant_uow(workspace_uuid):
        assert workspace_uuid == WORKSPACE_A
        yield SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: False)))

    app.persistence_mgr.tenant_uow = tenant_uow

    app.plugin_connector = Mock()
    app.plugin_connector.require_workspace_context = AsyncMock(side_effect=lambda context: context)
    app.workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(
            return_value=SimpleNamespace(
                instance_uuid=CONTEXT.instance_uuid,
                workspace_uuid=CONTEXT.workspace_uuid,
                placement_generation=CONTEXT.placement_generation,
            )
        )
    )
    return app


def _make_kb(plugin_id: str | None = 'author/engine') -> RuntimeKnowledgeBase:
    kb_entity = Mock()
    kb_entity.uuid = 'test-kb-uuid'
    kb_entity.workspace_uuid = WORKSPACE_A
    kb_entity.collection_id = 'test-collection'
    kb_entity.creation_settings = {}
    kb_entity.knowledge_engine_plugin_id = plugin_id
    return RuntimeKnowledgeBase(_make_app(), kb_entity, CONTEXT)


class TestStoreFile:
    @pytest.mark.asyncio
    async def test_store_file_creates_pending_record_and_user_task(self):
        kb = _make_kb()

        def create_user_task(coro, **kwargs):
            coro.close()
            return SimpleNamespace(id=17, kwargs=kwargs, task=Mock())

        kb.ap.task_mgr.create_user_task = Mock(side_effect=create_user_task)

        object_key = _upload_key('documents/test.pdf')
        task_id = await kb.store_file(CONTEXT, object_key)

        assert task_id == 17
        kb.ap.storage_mgr.storage_provider.exists.assert_awaited_once_with(object_key)
        kb.ap.persistence_mgr.execute_async.assert_awaited_once()
        call_kwargs = kb.ap.task_mgr.create_user_task.call_args.kwargs
        assert call_kwargs['kind'] == 'knowledge-operation'
        assert call_kwargs['name'] == f'knowledge-store-file-{object_key}'
        assert call_kwargs['label'] == f'Store file {object_key}'

    @pytest.mark.asyncio
    async def test_store_file_raises_when_source_file_missing(self):
        kb = _make_kb()
        kb.ap.storage_mgr.storage_provider.exists = AsyncMock(return_value=False)

        object_key = _upload_key('missing.pdf')
        with pytest.raises(WorkspaceNotFoundError, match='Upload not found'):
            await kb.store_file(CONTEXT, object_key)

        kb.ap.persistence_mgr.execute_async.assert_not_awaited()
        kb.ap.task_mgr.create_user_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_store_file_rejects_cross_workspace_upload_key(self):
        kb = _make_kb()
        other_context = ExecutionContext(
            instance_uuid=CONTEXT.instance_uuid,
            workspace_uuid='00000000-0000-0000-0000-00000000000b',
            placement_generation=CONTEXT.placement_generation,
        )

        with pytest.raises(WorkspaceNotFoundError, match='Upload not found'):
            await kb.store_file(CONTEXT, _upload_key('stolen.pdf', context=other_context))

        kb.ap.storage_mgr.storage_provider.exists.assert_not_awaited()
        kb.ap.persistence_mgr.execute_async.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_store_file_rejects_stale_generation_and_wrong_owner_type(self):
        kb = _make_kb()
        stale_context = ExecutionContext(
            instance_uuid=CONTEXT.instance_uuid,
            workspace_uuid=CONTEXT.workspace_uuid,
            placement_generation=CONTEXT.placement_generation + 1,
        )
        plugin_key = StorageMgr.scoped_object_key(
            CONTEXT,
            owner_type='plugin_config',
            owner='plugin:test',
            key='config.pdf',
        )

        for object_key in (_upload_key('stale.pdf', context=stale_context), plugin_key, 'raw.pdf'):
            with pytest.raises(WorkspaceNotFoundError, match='Upload not found'):
                await kb.store_file(CONTEXT, object_key)

        kb.ap.storage_mgr.storage_provider.exists.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_store_file_rolls_back_pending_record_when_task_capacity_is_exhausted(self):
        kb = _make_kb()
        object_key = _upload_key('queued.pdf')

        def reject(coro, **_kwargs):
            coro.close()
            raise TaskCapacityError('capacity')

        kb.ap.task_mgr.create_user_task.side_effect = reject

        with pytest.raises(TaskCapacityError, match='capacity'):
            await kb.store_file(CONTEXT, object_key)

        statements = [str(call.args[0]) for call in kb.ap.persistence_mgr.execute_async.await_args_list]
        assert any(statement.startswith('INSERT') for statement in statements)
        assert any(statement.startswith('DELETE') for statement in statements)


class TestStoreZipFile:
    @pytest.mark.asyncio
    async def test_store_zip_file_extracts_supported_files_and_skips_noise(self):
        kb = _make_kb()
        kb.ap.storage_mgr.storage_provider.load_bounded = AsyncMock(
            return_value=_make_zip_bytes(
                {
                    'doc1.pdf': b'pdf',
                    'doc2.txt': b'text',
                    'subdir/doc3.md': b'markdown',
                    'page.html': b'html',
                    'image.png': b'png',
                    '.hidden': b'hidden',
                    '__MACOSX/doc1.pdf': b'metadata',
                }
            )
        )
        kb.store_file = AsyncMock(side_effect=[17, 18, 19, 20])

        zip_key = _upload_key('archive.zip')
        task_id = await kb._store_zip_file(CONTEXT, zip_key, parser_plugin_id='parser/plugin')

        assert task_id == 17
        assert kb.ap.storage_mgr.storage_provider.save.await_count == 4
        saved_names = [call.args[0] for call in kb.ap.storage_mgr.storage_provider.save.await_args_list]
        assert {name.rsplit('.', 1)[-1] for name in saved_names} == {'pdf', 'txt', 'md', 'html'}
        for name in saved_names:
            StorageMgr.require_scoped_object_key(
                CONTEXT,
                name,
                expected_owner_type='upload_document',
            )
        forwarded_keys = [call.args[1] for call in kb.store_file.await_args_list]
        assert forwarded_keys == saved_names
        kb.ap.storage_mgr.storage_provider.delete.assert_awaited_once_with(zip_key)

    @pytest.mark.asyncio
    async def test_store_zip_file_raises_when_no_supported_files(self):
        kb = _make_kb()
        kb.ap.storage_mgr.storage_provider.load_bounded = AsyncMock(
            return_value=_make_zip_bytes({'image.png': b'png', 'video.mp4': b'video'})
        )
        kb.store_file = AsyncMock()

        with pytest.raises(Exception, match='No supported files found'):
            await kb._store_zip_file(CONTEXT, _upload_key('archive.zip'))

        kb.store_file.assert_not_awaited()
        kb.ap.storage_mgr.storage_provider.delete.assert_awaited_once_with(_upload_key('archive.zip'))

    @pytest.mark.asyncio
    async def test_store_zip_file_rejects_too_many_documents_before_extracting(self):
        kb = _make_kb()
        kb.ap.storage_mgr.storage_provider.load_bounded = AsyncMock(
            return_value=_make_zip_bytes({f'doc-{index}.txt': b'text' for index in range(9)})
        )
        kb.store_file = AsyncMock()

        with pytest.raises(ValueError, match='too many supported documents'):
            await kb._store_zip_file(CONTEXT, _upload_key('archive.zip'))

        kb.store_file.assert_not_awaited()
        kb.ap.storage_mgr.storage_provider.save.assert_not_awaited()
        kb.ap.storage_mgr.storage_provider.delete.assert_awaited_once_with(_upload_key('archive.zip'))

    @pytest.mark.asyncio
    async def test_store_zip_file_rejects_extreme_compression_ratio_before_extracting(self):
        kb = _make_kb()
        kb.ap.storage_mgr.storage_provider.load_bounded = AsyncMock(
            return_value=_make_zip_bytes(
                {'bomb.txt': b'A' * (1024 * 1024)},
                compression=zipfile.ZIP_DEFLATED,
            )
        )
        kb.store_file = AsyncMock()

        with pytest.raises(ValueError, match='compression-ratio limit'):
            await kb._store_zip_file(CONTEXT, _upload_key('archive.zip'))

        kb.store_file.assert_not_awaited()
        kb.ap.storage_mgr.storage_provider.save.assert_not_awaited()
        kb.ap.storage_mgr.storage_provider.delete.assert_awaited_once_with(_upload_key('archive.zip'))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('sizes', 'error'),
        [
            ([10 * 1024**2] * 4 + [0] * 4, None),
            ([1, 10 * 1024**2 + 1], 'ZIP document exceeds the file size limit: doc-1.txt'),
            ([10 * 1024**2] * 4 + [1], 'ZIP documents exceed the uncompressed size limit'),
        ],
        ids=['inclusive-file-total-and-count', 'member-one-byte-over', 'total-one-byte-over'],
    )
    async def test_document_limits_validate_the_whole_directory_before_saving(self, sizes, error):
        kb = _make_kb()
        # A gap longer than the DEFLATE window keeps this fixture below the ratio limit.
        block = random.Random(0).randbytes(2048) + bytes(65536)
        entries = {}
        for index, size in enumerate(sizes):
            block_with_tag = bytes([index]) + block
            entries[f'doc-{index}.txt'] = (block_with_tag * (size // len(block_with_tag) + 1))[:size]

        provider = kb.ap.storage_mgr.storage_provider
        provider.load_bounded.return_value = _make_zip_bytes(entries, compression=zipfile.ZIP_DEFLATED)
        kb._schedule_file = AsyncMock(side_effect=range(17, 25))
        key = _upload_key('archive.zip')

        if error:
            with pytest.raises(ValueError) as caught:
                await kb.store_file(CONTEXT, key)
            assert str(caught.value) == error
            provider.save.assert_not_awaited()
            kb._schedule_file.assert_not_awaited()
        else:
            assert await kb.store_file(CONTEXT, key, parser_plugin_id='parser/text') == 17
            saves = [call.args for call in provider.save.await_args_list]
            assert [value for _, value in saves] == list(entries.values())
            assert len({key for key, _ in saves}) == 8
            scheduled = [call.args for call in kb._schedule_file.await_args_list]
            expected = [(CONTEXT, saved_key, 'parser/text') for saved_key, _ in saves]
            assert [(ctx, row['file_name'], parser) for ctx, row, parser, _ in scheduled] == expected
        provider.delete.assert_awaited_once_with(key)

    @pytest.mark.asyncio
    @pytest.mark.parametrize('count', [1024, 1025])
    async def test_zip_entry_limit_counts_unsupported_entries_and_directories(self, count):
        kb = _make_kb()
        entries = {'note.txt': b'hello', **{f'{index}.png': b'' for index in range(count - 2)}}
        provider = kb.ap.storage_mgr.storage_provider
        provider.load_bounded.return_value = _make_zip_bytes(entries)  # Includes one directory.
        kb._schedule_file = AsyncMock(return_value=23)
        key = _upload_key('archive.zip')

        if count == 1024:
            assert await kb.store_file(CONTEXT, key) == 23
            assert [call.args[1] for call in provider.save.await_args_list] == [b'hello']
        else:
            with pytest.raises(ValueError, match='^ZIP archive contains too many entries$'):
                await kb.store_file(CONTEXT, key)
            provider.save.assert_not_awaited()
            kb._schedule_file.assert_not_awaited()
        provider.delete.assert_awaited_once_with(key)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('archive', 'exception', 'message'),
        [
            (b'', zipfile.BadZipFile, 'File is not a zip file'),
            (_make_zip_bytes({'note.txt': b'x'})[:-22], zipfile.BadZipFile, 'File is not a zip file'),
            (_make_zip_bytes({}), Exception, 'No supported files found in ZIP archive'),
            (_make_zip_bytes({'x.txt': b'x'}).replace(b'x.txt', b'\xff.txt'), UnicodeDecodeError, 'utf-8'),
        ],
        ids=['empty-upload', 'truncated-directory', 'empty-directory', 'invalid-utf8-name'],
    )
    async def test_invalid_archive_is_removed_without_publishing_members(self, archive, exception, message):
        kb = _make_kb()
        provider = kb.ap.storage_mgr.storage_provider
        provider.load_bounded.return_value = archive
        key = _upload_key('archive.zip')
        with pytest.raises(exception, match=message):
            await kb.store_file(CONTEXT, key)

        provider.delete.assert_awaited_once_with(key)
        provider.save.assert_not_awaited()
        kb.ap.persistence_mgr.execute_async.assert_not_awaited()
        kb.ap.task_mgr.create_user_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_unflagged_utf8_names_and_nontext_bytes_survive_a_corrupt_sibling(self, monkeypatch):
        kb = _make_kb()
        monkeypatch.setattr(uuid, 'uuid4', lambda: uuid.UUID(int=0))
        provider = kb.ap.storage_mgr.storage_provider
        payload = b'\xff\xfe\x00\x80\r\n'
        archive = _make_zip_bytes(
            {
                'bad.txt': b'bad checksum',
                'subdir/aa.MD': payload,
                'nested\\empty.TXT': b'',
                'nested\\.hidden\\ignored.md': b'hidden',
            }
        )
        # Both header names have the same byte length and the UTF-8 flag is clear.
        archive = archive.replace(b'aa.MD', 'é.MD'.encode()).replace(b'bad checksum', b'CRC mismatch')
        provider.load_bounded.return_value = archive
        kb._schedule_file = AsyncMock(side_effect=[71, 72])

        key = _upload_key('archive.zip')
        assert await kb.store_file(CONTEXT, key) == 71

        expected = [('subdir_é_00000000.MD', payload), ('nested_empty_00000000.TXT', b'')]
        owner = f'knowledge-base:{kb.get_uuid()}'
        assert [call.args for call in provider.save.await_args_list] == [
            (StorageMgr.scoped_object_key(CONTEXT, owner_type='upload_document', owner=owner, key=name), value)
            for name, value in expected
        ]
        provider.delete.assert_awaited_once_with(key)


@pytest.fixture
def local_kb(tmp_path, monkeypatch):
    kb = _make_kb()
    monkeypatch.setattr(localstorage, 'LOCAL_STORAGE_PATH', str(tmp_path))
    kb.ap.storage_mgr.storage_provider = localstorage.LocalStorageProvider(kb.ap)
    return kb


@pytest.mark.asyncio
@pytest.mark.parametrize('excess', [0, 1])
async def test_zip_archive_read_limit_is_inclusive(local_kb, tmp_path, excess):
    kb = local_kb
    archive = _make_zip_bytes({'note.txt': b'payload'})
    limit = len(archive) - excess
    kb.ap.instance_config.data = {'storage': {'max_object_read_bytes': limit}}
    key = _upload_key('input.zip')
    await kb.ap.storage_mgr.storage_provider.save(key, archive)
    kb._schedule_file = AsyncMock(return_value=27)

    if excess:
        with pytest.raises(ValueError, match=f'^Storage object exceeds the {limit}-byte read limit$'):
            await kb.store_file(CONTEXT, key)
        kb._schedule_file.assert_not_awaited()
        files = {p.relative_to(tmp_path).as_posix(): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
        assert files == {key: archive}
    else:
        assert await kb.store_file(CONTEXT, key) == 27
        assert [p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()] == [b'payload']


@pytest.mark.asyncio
@pytest.mark.parametrize('capacity_error', [False, True], ids=['continue', 'stop-at-capacity'])
async def test_mid_import_rejection_removes_only_the_unadmitted_file_and_row(local_kb, tmp_path, capacity_error):
    kb = local_kb
    engine = create_async_engine('sqlite+aiosqlite://')
    kb.ap.persistence_mgr = PersistenceManager(kb.ap)
    kb.ap.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    key = _upload_key('input.zip')
    archive = _make_zip_bytes({'first.md': b'first', 'rejected.pdf': b'rejected', 'last.txt': b'last'})
    await kb.ap.storage_mgr.storage_provider.save(key, archive)

    def admit(coro, *, name, **kwargs):
        coro.close()
        if name.endswith('.pdf'):
            if capacity_error:
                raise TaskCapacityError('queue full')
            raise RuntimeError('task rejected')
        return SimpleNamespace(id=17 if name.endswith('.md') else 19, task=Mock())

    kb.ap.task_mgr.create_user_task.side_effect = admit
    try:
        async with engine.begin() as conn:
            await conn.run_sync(KnowledgeBase.__table__.create)
            await conn.run_sync(File.__table__.create)
            await conn.execute(sqlalchemy.insert(KnowledgeBase).values(uuid=kb.get_uuid(), workspace_uuid=WORKSPACE_A))

        if capacity_error:
            with pytest.raises(TaskCapacityError, match='^queue full$'):
                await kb.store_file(CONTEXT, key)
            expected = {'md': b'first'}
        else:
            assert await kb.store_file(CONTEXT, key) == 17
            expected = {'md': b'first', 'txt': b'last'}

        async with engine.connect() as conn:
            rows = (await conn.execute(sqlalchemy.select(File.__table__))).all()
        files = {p.relative_to(tmp_path).as_posix(): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
        assert files == {row.file_name: expected[row.extension] for row in rows}
        assert sorted((row.extension, row.status, row.workspace_uuid, row.kb_id) for row in rows) == [
            (ext, 'pending', WORKSPACE_A, kb.get_uuid()) for ext in sorted(expected)
        ]
    finally:
        await engine.dispose()


class TestStoreFileTask:
    @pytest.mark.asyncio
    async def test_parser_receives_original_bytes_and_engine_receives_parsed_metadata(self):
        kb = _make_kb()
        key = _upload_key('document.txt')
        file = SimpleNamespace(uuid='document-id', file_name=key, extension='txt', artifact_id=None)
        payload = b'\xff\xfeA\x00'
        parsed = {'text': 'A', 'metadata': {'title': 'Résumé', 'page': 0}}
        kb.ap.storage_mgr.storage_provider.load_bounded.return_value = payload
        kb.ap.plugin_connector.call_parser = AsyncMock(return_value=parsed)
        kb.ap.plugin_connector.call_rag_ingest = AsyncMock(
            return_value={'status': 'completed', 'document_id': 'remote'}
        )

        await kb._store_file_task(CONTEXT, file, Mock(), parser_plugin_id='parser/text', file_size=len(payload))

        kb.ap.plugin_connector.call_parser.assert_awaited_once_with(
            'parser/text', {'mime_type': 'text/plain', 'filename': key, 'metadata': {}}, payload
        )
        plugin, context = kb.ap.plugin_connector.call_rag_ingest.await_args.args
        assert plugin == 'author/engine'
        assert context['parsed_content'] == parsed
        assert context['file_object'] == {
            'storage_path': key,
            'metadata': {
                'document_id': file.uuid,
                'filename': key,
                'extension': 'txt',
                'file_size': 4,
                'mime_type': 'text/plain',
                'knowledge_base_id': kb.get_uuid(),
            },
        }

    @pytest.mark.asyncio
    async def test_store_file_task_opens_uow_before_first_database_helper(self):
        kb = _make_kb()
        active_workspace = contextvars.ContextVar('rag_task_workspace', default=None)
        observed = []

        @asynccontextmanager
        async def tenant_uow(workspace_uuid):
            token = active_workspace.set(workspace_uuid)
            try:
                yield
            finally:
                active_workspace.reset(token)

        kb.ap.persistence_mgr.mode = SimpleNamespace(value='cloud_runtime')
        kb.ap.persistence_mgr.tenant_uow = tenant_uow

        async def assert_execution_context(_context):
            observed.append(active_workspace.get())

        kb._assert_execution_context = AsyncMock(side_effect=assert_execution_context)
        kb._set_file_status = AsyncMock(side_effect=[True, True])
        kb._ingest_document = AsyncMock(return_value={'status': 'completed', 'document_id': 'file-uuid'})
        object_key = _upload_key('scoped.pdf')
        file_obj = SimpleNamespace(uuid='file-uuid', file_name=object_key, extension='pdf', artifact_id=None)

        await kb._store_file_task(CONTEXT, file_obj, Mock())

        assert observed[0] == WORKSPACE_A

    @pytest.mark.asyncio
    async def test_store_file_task_marks_completed_and_cleans_storage(self):
        kb = _make_kb()
        kb._ingest_document = AsyncMock(return_value={'status': 'completed', 'document_id': 'file-uuid'})
        object_key = _upload_key('test.pdf')
        file_obj = SimpleNamespace(uuid='file-uuid', file_name=object_key, extension='pdf', artifact_id=None)
        task_context = Mock()

        await kb._store_file_task(CONTEXT, file_obj, task_context)

        task_context.set_current_action.assert_called_once_with('Processing file')
        kb.ap.storage_mgr.storage_provider.size.assert_awaited_once_with(object_key)
        kb._ingest_document.assert_awaited_once()
        statements = [call.args[0].compile().params for call in kb.ap.persistence_mgr.execute_async.await_args_list]
        assert [params['status'] for params in statements] == ['processing', 'completed']
        assert statements[-1]['engine_document_id'] == 'file-uuid'
        kb.ap.storage_mgr.storage_provider.delete.assert_awaited_once_with(object_key)

    @pytest.mark.asyncio
    async def test_store_file_task_marks_failed_and_cleans_storage(self):
        kb = _make_kb()
        kb._ingest_document = AsyncMock(
            return_value={'status': 'failed', 'error_message': 'parser failed', 'document_id': 'file-uuid'}
        )
        object_key = _upload_key('bad.pdf')
        file_obj = SimpleNamespace(uuid='file-uuid', file_name=object_key, extension='pdf', artifact_id=None)
        task_context = Mock()

        with pytest.raises(Exception, match='parser failed'):
            await kb._store_file_task(CONTEXT, file_obj, task_context)

        statements = [call.args[0].compile().params for call in kb.ap.persistence_mgr.execute_async.await_args_list]
        assert [params['status'] for params in statements] == ['processing', 'failed']
        assert statements[-1]['engine_document_id'] == 'file-uuid'
        kb.ap.storage_mgr.storage_provider.delete.assert_awaited_once_with(object_key)


class TestDeleteDocument:
    @pytest.mark.asyncio
    async def test_delete_document_returns_false_when_no_plugin_id(self):
        kb = _make_kb(plugin_id=None)

        result = await kb._delete_document(CONTEXT, 'doc-id')

        assert result is False

    @pytest.mark.asyncio
    async def test_delete_document_calls_configured_rag_plugin(self):
        kb = _make_kb()
        kb.ap.plugin_connector.call_rag_delete_document = AsyncMock(return_value=True)

        result = await kb._delete_document(CONTEXT, 'doc-id')

        assert result is True
        kb.ap.plugin_connector.call_rag_delete_document.assert_awaited_once_with(
            'author/engine', 'doc-id', 'test-kb-uuid'
        )

    @pytest.mark.asyncio
    async def test_delete_document_returns_false_on_plugin_error(self):
        kb = _make_kb()
        kb.ap.plugin_connector.call_rag_delete_document = AsyncMock(side_effect=Exception('plugin error'))

        result = await kb._delete_document(CONTEXT, 'doc-id')

        assert result is False
        kb.ap.logger.error.assert_called_once()
