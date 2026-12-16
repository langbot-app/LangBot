"""Real database regressions for Host/engine identity; no live plugin or customer data."""

import asyncio
import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.artifact import Artifact
from langbot.pkg.entity.persistence.content import ContentObject
from langbot.pkg.entity.persistence.skill import SkillVersion
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence import alembic_runner
from langbot.pkg.persistence.alembic_runner import (
    get_alembic_current,
    run_alembic_downgrade,
    run_alembic_stamp,
    run_alembic_upgrade,
)
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.rag.knowledge.kbmgr import RuntimeKnowledgeBase
from langbot.pkg.workspace.errors import WorkspaceNotFoundError

OLD_HEAD = '0024_passkey_credentials'


def current_head() -> str:
    """Resolve the live Alembic head instead of pinning a revision number.

    Parallel migrations (the TOTP and RAG document identity branches) are joined
    by a merge revision, so the head moves whenever either branch gains a new
    migration. Resolving it here keeps this test from needing an edit each time.
    """

    cfg = AlembicConfig()
    cfg.set_main_option('script_location', str(alembic_runner._ALEMBIC_DIR))
    return ScriptDirectory.from_config(cfg).get_current_head()


# The document identity work lives on its own branch: upgrades that exercise it
# must name the revision explicitly, because upgrading to the head would now
# also traverse the unrelated TOTP branch that shares this merge point.
DOCUMENT_IDENTITY_REVISION = '0025_rag_document_identity'
CONTEXT = ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=5)


@pytest_asyncio.fixture(params=['sqlite', pytest.param('postgres', marks=pytest.mark.postgres)])
async def database(request, tmp_path):
    admin = None
    schema = 'ke_identity_' + uuid.uuid4().hex
    if request.param == 'postgres':
        url = os.environ.get('TEST_POSTGRES_URL')
        if not url:
            pytest.skip('TEST_POSTGRES_URL is required for disposable PostgreSQL tests')
        admin = create_async_engine(url)
        async with admin.begin() as conn:
            await conn.execute(sa.text(f'CREATE SCHEMA {schema}'))
        engine = create_async_engine(url, connect_args={'server_settings': {'search_path': schema}})
    else:
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "identity.db"}')

        @sa.event.listens_for(engine.sync_engine, 'connect')
        def enable_foreign_keys(connection, _):
            connection.execute('PRAGMA foreign_keys=ON')

    try:
        yield engine
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as conn:
                await conn.execute(sa.text(f'DROP SCHEMA {schema} CASCADE'))
            await admin.dispose()


async def create_schema(engine, *, legacy=False):
    # Only the fixture-owned dependency closure; never all imported application tables.
    # Full-head upgrades also create the manual migration journal, whose scoped
    # foreign key requires the historical legacy_pipelines table.
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync: Base.metadata.create_all(
                sync, tables=[User.__table__, Workspace.__table__, LegacyPipeline.__table__, KnowledgeBase.__table__]
            )
        )
        if legacy:
            # Exact pre-0025 File shape, NOT current metadata stamped with an old revision.
            await conn.execute(
                sa.text("""CREATE TABLE knowledge_base_files (
                uuid VARCHAR(255) PRIMARY KEY UNIQUE,
                workspace_uuid VARCHAR(36) NOT NULL REFERENCES workspaces(uuid) ON DELETE CASCADE,
                kb_id VARCHAR(255), file_name VARCHAR, extension VARCHAR, created_at TIMESTAMP, status VARCHAR,
                CONSTRAINT uq_knowledge_base_files_workspace_uuid UNIQUE (workspace_uuid, uuid),
                CONSTRAINT fk_knowledge_base_files_workspace_kb FOREIGN KEY (workspace_uuid, kb_id)
                    REFERENCES knowledge_bases(workspace_uuid, uuid) ON DELETE CASCADE
            )""")
            )
            await conn.execute(
                sa.text(
                    'CREATE INDEX ix_knowledge_base_files_workspace_kb ON knowledge_base_files (workspace_uuid, kb_id)'
                )
            )
        else:
            await conn.run_sync(
                lambda sync: Base.metadata.create_all(
                    sync, tables=[ContentObject.__table__, SkillVersion.__table__, Artifact.__table__, File.__table__]
                )
            )
        for workspace in ('workspace-a', 'workspace-b'):
            await conn.execute(
                sa.insert(Workspace).values(
                    uuid=workspace,
                    instance_uuid='instance-a',
                    name=workspace,
                    slug=workspace,
                    source='cloud_projection',
                )
            )
        for kb, workspace in [('kb-a', 'workspace-a'), ('kb-other', 'workspace-a'), ('kb-b', 'workspace-b')]:
            await conn.execute(
                sa.insert(KnowledgeBase).values(
                    uuid=kb,
                    workspace_uuid=workspace,
                    name=kb,
                    knowledge_engine_plugin_id='author/engine',
                    collection_id=kb,
                )
            )


@pytest_asyncio.fixture
async def runtime(database):
    await create_schema(database)
    ap = SimpleNamespace(
        logger=Mock(),
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(
                return_value=SimpleNamespace(
                    instance_uuid='instance-a',
                    placement_generation=5,
                )
            )
        ),
        storage_mgr=SimpleNamespace(
            require_scoped_object_key=Mock(),
            size_scoped_object_key=AsyncMock(return_value=12),
            delete_scoped_object_key=AsyncMock(),
        ),
        plugin_connector=SimpleNamespace(
            require_workspace_context=AsyncMock(side_effect=lambda context: context),
            call_rag_ingest=AsyncMock(return_value={'document_id': 'upstream-id', 'status': 'processing'}),
            call_rag_delete_document=AsyncMock(return_value=True),
        ),
    )
    ap.persistence_mgr = PersistenceManager(ap)
    ap.persistence_mgr.db = SimpleNamespace(get_engine=lambda: database)
    kb = KnowledgeBase(uuid='kb-a', workspace_uuid='workspace-a', name='kb', knowledge_engine_plugin_id='author/engine')
    return RuntimeKnowledgeBase(ap, kb, CONTEXT)


async def seed(runtime, *, status='pending', file_id='host-id', workspace='workspace-a', kb='kb-a'):
    values = dict(
        uuid=file_id, workspace_uuid=workspace, kb_id=kb, file_name='upload.txt', extension='txt', status=status
    )
    await runtime.ap.persistence_mgr.execute_async(sa.insert(File).values(**values))
    return File(**values)


async def read_file_row(runtime, file_id='host-id'):
    # A fresh connection proves committed state rather than an identity-map/mock result.
    async with runtime.ap.persistence_mgr.get_db_engine().connect() as conn:
        row = (await conn.execute(sa.select(File).where(File.uuid == file_id))).first()
        return None if row is None else dict(row._mapping)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'engine_id', ['dify-upstream', 'fastgpt-collection', 'ragflow-upstream', 'host-id', ' opaque ID ']
)
@pytest.mark.contract('rag_identity')
async def test_ingest_persists_exact_engine_identity_and_restart_delete(runtime, engine_id):
    file = await seed(runtime)
    runtime.ap.plugin_connector.call_rag_ingest.return_value['document_id'] = engine_id
    await runtime._store_file_task(CONTEXT, file, Mock())
    row = await read_file_row(runtime)
    assert row['uuid'] == 'host-id'
    assert row.get('engine_document_id') == engine_id
    assert row['status'] == 'completed'
    restarted = RuntimeKnowledgeBase(runtime.ap, runtime.knowledge_base_entity, CONTEXT)
    await restarted.delete_file(CONTEXT, 'host-id')
    runtime.ap.plugin_connector.call_rag_delete_document.assert_awaited_once_with('author/engine', engine_id, 'kb-a')
    assert await read_file_row(runtime) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [False, None, 0, 1, 'true', {}])
async def test_delete_without_explicit_confirmation_preserves_row(runtime, response):
    await seed(runtime, status='completed')
    runtime.ap.plugin_connector.call_rag_delete_document.return_value = response
    with pytest.raises(RuntimeError, match='delet'):
        await runtime.delete_file(CONTEXT, 'host-id')
    assert await read_file_row(runtime) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['exception', 'missing_plugin'])
async def test_delete_unavailable_retains_row(runtime, failure):
    await seed(runtime, status='completed')
    if failure == 'exception':
        runtime.ap.plugin_connector.call_rag_delete_document.side_effect = RuntimeError('upstream offline')
    else:
        runtime.knowledge_base_entity.knowledge_engine_plugin_id = None
    with pytest.raises(RuntimeError, match='delet'):
        await runtime.delete_file(CONTEXT, 'host-id')
    assert await read_file_row(runtime) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['pending', 'processing'])
async def test_delete_rejects_inflight_ingestion(runtime, status):
    await seed(runtime, status=status)
    with pytest.raises(RuntimeError, match='ingest'):
        await runtime.delete_file(CONTEXT, 'host-id')
    runtime.ap.plugin_connector.call_rag_delete_document.assert_not_awaited()
    assert await read_file_row(runtime) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize('document_id', [None, '', '   ', 123, [], {}])
async def test_invalid_response_identity_cannot_complete(runtime, document_id):
    file = await seed(runtime)
    runtime.ap.plugin_connector.call_rag_ingest.return_value = {'status': 'completed', 'document_id': document_id}
    with pytest.raises(ValueError, match='document_id'):
        await runtime._store_file_task(CONTEXT, file, Mock())
    assert (await read_file_row(runtime))['status'] == 'interrupted'


@pytest.mark.asyncio
async def test_missing_response_identity_cannot_complete(runtime):
    file = await seed(runtime)
    runtime.ap.plugin_connector.call_rag_ingest.return_value = {'status': 'completed'}
    with pytest.raises(ValueError, match='document_id'):
        await runtime._store_file_task(CONTEXT, file, Mock())
    assert (await read_file_row(runtime))['status'] == 'interrupted'


@pytest.mark.asyncio
async def test_failed_ingestion_retains_returned_identity_for_cleanup(runtime):
    file = await seed(runtime)
    runtime.ap.plugin_connector.call_rag_ingest.return_value = {
        'document_id': 'uploaded-before-parsing-failed',
        'status': 'failed',
        'error_message': 'parsing failed',
    }
    with pytest.raises(Exception, match='parsing failed'):
        await runtime._store_file_task(CONTEXT, file, Mock())
    row = await read_file_row(runtime)
    assert row['status'] == 'failed'
    assert row.get('engine_document_id') == 'uploaded-before-parsing-failed'
    await runtime.delete_file(CONTEXT, 'host-id')
    runtime.ap.plugin_connector.call_rag_delete_document.assert_awaited_once_with(
        'author/engine', 'uploaded-before-parsing-failed', 'kb-a'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['completed', 'failed'])
async def test_legacy_rows_use_host_id_only_with_confirmed_delete(runtime, status):
    await seed(runtime, status=status)
    await runtime.delete_file(CONTEXT, 'host-id')
    runtime.ap.plugin_connector.call_rag_delete_document.assert_awaited_once_with('author/engine', 'host-id', 'kb-a')
    assert await read_file_row(runtime) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('workspace,kb', [('workspace-a', 'kb-other'), ('workspace-b', 'kb-b')])
async def test_status_update_and_delete_do_not_touch_other_scope(runtime, workspace, kb):
    await seed(runtime, workspace=workspace, kb=kb)
    assert not await runtime._set_file_status(CONTEXT, 'host-id', 'processing')
    with pytest.raises(WorkspaceNotFoundError):
        await runtime.delete_file(CONTEXT, 'host-id')
    assert (await read_file_row(runtime))['status'] == 'pending'
    runtime.ap.plugin_connector.call_rag_delete_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_rechecks_generation_after_plugin_response(runtime):
    await seed(runtime, status='completed')

    async def delete(*_):
        runtime.ap.workspace_service.get_execution_binding.side_effect = WorkspaceNotFoundError('stale placement')
        return True

    runtime.ap.plugin_connector.call_rag_delete_document.side_effect = delete
    with pytest.raises(WorkspaceNotFoundError):
        await runtime.delete_file(CONTEXT, 'host-id')
    assert await read_file_row(runtime) is not None


@pytest.mark.asyncio
async def test_ingest_rechecks_generation_before_mapping_write(runtime):
    file = await seed(runtime)

    async def ingest(*_):
        runtime.ap.workspace_service.get_execution_binding.side_effect = WorkspaceNotFoundError('stale placement')
        return {'document_id': 'upstream-id', 'status': 'completed'}

    runtime.ap.plugin_connector.call_rag_ingest.side_effect = ingest
    with pytest.raises(WorkspaceNotFoundError):
        await runtime._store_file_task(CONTEXT, file, Mock())
    row = await read_file_row(runtime)
    assert row['status'] == 'processing'
    assert row.get('engine_document_id') is None
    runtime.ap.storage_mgr.delete_scoped_object_key.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_delete_cannot_remove_ingestion_tracking(runtime):
    file = await seed(runtime)
    entered, release = asyncio.Event(), asyncio.Event()

    async def ingest(*_):
        entered.set()
        await release.wait()
        return {'document_id': 'upstream-id', 'status': 'completed'}

    runtime.ap.plugin_connector.call_rag_ingest.side_effect = ingest
    task = asyncio.create_task(runtime._store_file_task(CONTEXT, file, Mock()))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(RuntimeError, match='ingest'):
            await runtime.delete_file(CONTEXT, 'host-id')
    finally:
        release.set()
        await task
    assert (await read_file_row(runtime)).get('engine_document_id') == 'upstream-id'


@pytest.mark.asyncio
async def test_identity_and_completion_are_one_atomic_write(runtime):
    file = await seed(runtime)
    engine = runtime.ap.persistence_mgr.get_db_engine()
    attempts = []

    def reject_completion(_conn, _cursor, statement, parameters, _context, _many):
        if statement.startswith('UPDATE knowledge_base_files') and 'completed' in parameters:
            attempts.append(statement)
            raise RuntimeError('fixture mapping write failure')

    sa.event.listen(engine.sync_engine, 'before_cursor_execute', reject_completion)
    try:
        with pytest.raises(RuntimeError, match='mapping write failure'):
            await runtime._store_file_task(CONTEXT, file, Mock())
    finally:
        sa.event.remove(engine.sync_engine, 'before_cursor_execute', reject_completion)
    assert len(attempts) == 1
    assert 'engine_document_id=' in attempts[0]
    row = await read_file_row(runtime)
    assert row['status'] != 'completed'
    assert row.get('engine_document_id') == 'upstream-id'


@pytest.mark.asyncio
async def test_populated_legacy_migration_roundtrip(database):
    await create_schema(database, legacy=True)
    async with database.begin() as conn:
        await conn.execute(
            sa.text("""INSERT INTO knowledge_base_files
            (uuid, workspace_uuid, kb_id, file_name, extension, status)
            VALUES ('legacy', 'workspace-a', 'kb-a', 'original.txt', 'txt', 'completed')""")
        )
        assert 'engine_document_id' not in await conn.run_sync(
            lambda sync: {col['name'] for col in sa.inspect(sync).get_columns('knowledge_base_files')}
        )
    await run_alembic_stamp(database, OLD_HEAD)
    await run_alembic_upgrade(database, DOCUMENT_IDENTITY_REVISION)
    async with database.connect() as conn:
        columns = await conn.run_sync(lambda sync: sa.inspect(sync).get_columns('knowledge_base_files'))
        assert 'engine_document_id' in {col['name'] for col in columns}
        assert next(col for col in columns if col['name'] == 'engine_document_id')['nullable']
        row = (await conn.execute(sa.text('SELECT * FROM knowledge_base_files'))).mappings().one()
        assert row['uuid'] == 'legacy' and row['status'] == 'completed'
        assert row['engine_document_id'] is None
    assert await get_alembic_current(database) == DOCUMENT_IDENTITY_REVISION
    await run_alembic_upgrade(database, DOCUMENT_IDENTITY_REVISION)
    await run_alembic_stamp(database, OLD_HEAD)
    await run_alembic_upgrade(database, DOCUMENT_IDENTITY_REVISION)
    await run_alembic_downgrade(database, OLD_HEAD)
    async with database.connect() as conn:
        assert 'engine_document_id' not in await conn.run_sync(
            lambda sync: {col['name'] for col in sa.inspect(sync).get_columns('knowledge_base_files')}
        )
        assert (await conn.execute(sa.text('SELECT uuid FROM knowledge_base_files'))).scalar_one() == 'legacy'
    await run_alembic_upgrade(database)


@pytest.mark.asyncio
async def test_published_document_identity_branch_converges_to_release_head(database):
    await create_schema(database, legacy=True)
    await run_alembic_stamp(database, OLD_HEAD)
    await run_alembic_upgrade(database, DOCUMENT_IDENTITY_REVISION)
    async with database.begin() as conn:
        await conn.execute(
            sa.text("""INSERT INTO knowledge_base_files
            (uuid, workspace_uuid, kb_id, file_name, extension, status, engine_document_id)
            VALUES ('host-stable', 'workspace-a', 'kb-a', 'original.txt', 'txt', 'completed', 'opaque-engine-id')""")
        )
    await run_alembic_upgrade(database)
    await run_alembic_upgrade(database)
    assert await get_alembic_current(database) == current_head()
    async with database.connect() as conn:
        row = (await conn.execute(sa.text('SELECT * FROM knowledge_base_files'))).mappings().one()
        assert row['uuid'] == 'host-stable'
        assert row['engine_document_id'] == 'opaque-engine-id'
        assert row['status'] == 'completed'
        tables = await conn.run_sync(lambda sync: sa.inspect(sync).get_table_names())
        assert 'pipeline_migration_snapshots' in tables


@pytest.mark.asyncio
async def test_fresh_metadata_then_migration_is_idempotent(database):
    await create_schema(database)
    await run_alembic_stamp(database, OLD_HEAD)
    await run_alembic_upgrade(database)
    assert await get_alembic_current(database) == current_head()
    async with database.connect() as conn:
        assert 'engine_document_id' in await conn.run_sync(
            lambda sync: {col['name'] for col in sa.inspect(sync).get_columns('knowledge_base_files')}
        )


@pytest.mark.asyncio
async def test_full_text_migration_preserves_legacy_and_guards_downgrade(database):
    previous = '0074_drop_workflow_is_enabled'
    await create_schema(database)
    async with database.begin() as conn:
        await conn.execute(
            sa.update(KnowledgeBase)
            .where(KnowledgeBase.uuid == 'kb-a')
            .values(creation_settings={'embedding_model_uuid': 'model'}, retrieval_settings={'search_type': 'hybrid'})
        )
        await conn.execute(sa.text('ALTER TABLE knowledge_bases DROP COLUMN retrieval_mode'))
    await run_alembic_stamp(database, previous)
    await run_alembic_upgrade(database, '0075_knowledge_full_text')
    await run_alembic_downgrade(database, previous)
    await run_alembic_upgrade(database, '0075_knowledge_full_text')

    async with database.begin() as conn:
        old = (await conn.execute(sa.select(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a'))).mappings().one()
        assert old['collection_id'] == 'kb-a' and old['retrieval_mode'] == 'legacy'
        assert old['creation_settings'] == {'embedding_model_uuid': 'model'}
        assert old['retrieval_settings'] == {'search_type': 'hybrid'}
        await conn.execute(
            sa.update(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-b').values(retrieval_mode='full_text')
        )
    with pytest.raises(RuntimeError, match='full-text knowledge bases exist'):
        await run_alembic_downgrade(database, previous)
    assert await get_alembic_current(database) == '0075_knowledge_full_text'


@pytest.mark.asyncio
async def test_full_text_index_tracks_updates_and_cascading_deletes(database):
    from langbot.pkg.entity.persistence.rag import KnowledgeDocument, KnowledgeTextChunk
    from langbot.pkg.persistence.dialect import knowledge_search_query

    await create_schema(database)
    await run_alembic_stamp(database, '0074_drop_workflow_is_enabled')
    await run_alembic_upgrade(database)
    manager = PersistenceManager(SimpleNamespace())
    manager.db = SimpleNamespace(get_engine=lambda: database)
    chunks = KnowledgeTextChunk.__table__
    document = {'workspace_uuid': 'workspace-a', 'kb_id': 'kb-a', 'document_id': 'doc'}
    async with manager.tenant_uow('workspace-a') as uow:
        await uow.execute(
            sa.update(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a').values(retrieval_mode='full_text')
        )
        await uow.execute(sa.insert(KnowledgeDocument).values(**document))
        await uow.execute(
            chunks.insert().values(
                **document, chunk_id='c1', position=0, text='蓝色柜', indexed_text='蓝色 色柜', attributes={}
            )
        )
        search = knowledge_search_query(database, chunks, '"蓝色"').where(
            chunks.c.workspace_uuid == 'workspace-a', chunks.c.kb_id == 'kb-a'
        )
        assert (await uow.execute(search)).scalar_one() == 'c1'
        await uow.execute(chunks.update().where(chunks.c.chunk_id == 'c1').values(indexed_text='red'))
        assert (await uow.execute(search)).first() is None
        await uow.execute(sa.delete(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a'))
        assert (await uow.execute(sa.select(chunks.c.chunk_id))).first() is None


@pytest_asyncio.fixture
async def text_runtime(runtime, database):
    from langbot.pkg.rag.service.runtime import RAGRuntimeService

    await run_alembic_stamp(database, '0074_drop_workflow_is_enabled')
    await run_alembic_upgrade(database)
    async with database.begin() as conn:
        await conn.execute(sa.update(KnowledgeBase).values(retrieval_mode='full_text'))
    runtime.knowledge_base_entity.retrieval_mode = 'full_text'
    runtime.ap.rag_runtime_service = RAGRuntimeService(runtime.ap)  # No vector manager or embedding model.
    return runtime


@pytest.mark.asyncio
async def test_text_only_runtime_publishes_completed_files_and_scopes_all_operations(text_runtime, database):
    runtime = text_runtime
    service = runtime.ap.rag_runtime_service
    await seed(runtime, status='processing')
    attrs = [{'file_id': 'host-id', 'chunk_index': i} for i in range(2)]
    await service.vector_upsert(CONTEXT, 'kb-a', None, ['a', 'b'], attrs, ['星港列车', '最后一班是七点'])
    assert await service.vector_search(CONTEXT, 'kb-a', [], 5, query_text='星港') == []
    assert await service.vector_list(CONTEXT, 'kb-a') == ([], 0)
    with pytest.raises(WorkspaceNotFoundError):
        await service.vector_upsert(CONTEXT, 'kb-other', None, ['a'], attrs[:1], ['错误的知识库'])
    with pytest.raises(WorkspaceNotFoundError):
        await service.vector_search(CONTEXT, 'kb-b', [], 5, query_text='星港')

    # An interrupted second file must not crowd the completed file out of top-k.
    await seed(runtime, file_id='aborted', status='processing')
    with pytest.raises(ValueError, match='another file'):
        await service.vector_upsert(CONTEXT, 'kb-a', None, ['a'], [{'file_id': 'aborted'}], ['冲突'])
    await service.vector_upsert(CONTEXT, 'kb-a', None, ['c'], [{'file_id': 'aborted'}], ['星港 星港 星港'])
    async with database.begin() as conn:
        await conn.execute(sa.update(File).where(File.uuid == 'aborted').values(status='interrupted'))
        await conn.execute(sa.update(File).where(File.uuid == 'host-id').values(status='completed'))
    with pytest.raises(WorkspaceNotFoundError):
        await service.vector_upsert(CONTEXT, 'kb-a', None, ['a'], attrs[:1], ['迟到的写入'])
    results = await service.vector_search(CONTEXT, 'kb-a', [], 1, query_text='星港')
    assert [(r['id'], r['metadata']['text']) for r in results] == [('a', '星港列车')]
    assert results[0]['metadata']['_langbot_knowledge_base_uuid'] == 'kb-a'
    filters = {'$and': [{'file_id': 'host-id'}, {'chunk_index': {'$in': [1]}}]}
    items, count = await service.vector_list(CONTEXT, 'kb-a', filters)
    assert count == 1 and items[0]['document'] == '最后一班是七点'
    assert await service.vector_delete(CONTEXT, 'kb-other', file_ids=['host-id']) == 0
    assert await service.vector_delete(CONTEXT, 'kb-a', file_ids=['host-id']) == 2
    assert await service.vector_search(CONTEXT, 'kb-a', [], 5, query_text='星港') == []
    assert await service.vector_list(CONTEXT, 'kb-a') == ([], 0)


@pytest.mark.asyncio
async def test_read_passages_returns_ordered_scoped_source_text(text_runtime, database):
    runtime = text_runtime
    store = runtime.ap.rag_runtime_service.text_store
    await seed(runtime, file_id='doc', status='processing')
    long_text = '长' * 4096 + '结尾'
    # Out-of-order uploads, multiple rows per source passage, and gaps in source positions.
    await store.upsert(
        CONTEXT,
        'kb-a',
        ['last', 'child0', 'child1', 'qa0', 'qa1', 'first'],
        [long_text, 'part0', 'part1', 'topic', 'transit', 'first passage'],
        [
            {'file_id': 'doc', 'chunk_index': 30},
            {'file_id': 'doc', 'parent_index': 20, 'text': 'parent passage'},
            {'file_id': 'doc', 'parent_index': 20, 'text': 'parent passage'},
            {'file_id': 'doc', 'chunk_index': 8, 'source_chunk': 'source', 'text': 'answer0'},
            {'file_id': 'doc', 'chunk_index': 8, 'source_chunk': 'source', 'text': 'answer1'},
            {'file_id': 'doc', 'chunk_index': 0},
        ],
    )
    # The same chunk ID can legitimately exist in other collections and Workspaces.
    other = ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-b', placement_generation=5)
    for context, kb, file_id, chunk in (
        (CONTEXT, 'kb-other', 'foreign-kb', 'qa1'),
        (other, 'kb-b', 'foreign-workspace', 'qa1'),
        (CONTEXT, 'kb-a', 'other-doc', 'unrelated'),
    ):
        await seed(runtime, workspace=context.workspace_uuid, kb=kb, file_id=file_id, status='processing')
        await store.upsert(context, kb, [chunk], ['unrelated'], [{'file_id': file_id, 'chunk_index': 7}])
    async with database.begin() as conn:
        await conn.execute(sa.update(File).values(status='completed'))

    hits = await store.search(CONTEXT, 'kb-a', 'transit', 1)
    assert hits[0]['id'] == 'qa1'
    neighbors = await runtime.read_passages(CONTEXT, chunk_id=hits[0]['id'], window=1)
    assert neighbors == {
        'document_id': 'doc',
        'next_offset': 3,
        'items': [
            {'chunk_id': 'first', 'position': 0, 'text': 'first passage'},
            {'chunk_id': 'qa1', 'position': 8, 'text': 'source'},
            {'chunk_id': 'child0', 'position': 20, 'text': 'parent passage'},
        ],
    }
    parent = await runtime.read_passages(CONTEXT, chunk_id='child1', window=0)
    assert parent['items'] == [{'chunk_id': 'child1', 'position': 20, 'text': 'parent passage'}]
    first = await runtime.read_passages(CONTEXT, document_id='doc', limit=2)
    assert [item['position'] for item in first['items']] == [0, 8]
    second = await runtime.read_passages(CONTEXT, document_id='doc', offset=first['next_offset'], limit=2)
    assert second['next_offset'] is None and [item['position'] for item in second['items']] == [20, 30]
    clipped = second['items'][1]
    assert clipped['next_text_offset'] == len(clipped['text']) == 4096
    tail = await runtime.read_passages(
        CONTEXT, chunk_id=clipped['chunk_id'], window=0, text_offset=clipped['next_text_offset']
    )
    assert clipped['text'] + tail['items'][0]['text'] == long_text
    assert 'next_text_offset' not in tail['items'][0]
    assert (await runtime.read_passages(CONTEXT, document_id='doc', offset=100))['items'] == []
    for selection in ({'chunk_id': 'absent'}, {'document_id': 'foreign-kb'}, {'document_id': 'absent', 'offset': 2}):
        with pytest.raises(WorkspaceNotFoundError):
            await runtime.read_passages(CONTEXT, **selection)
    with pytest.raises(WorkspaceNotFoundError):
        await runtime.read_passages(other, chunk_id='qa1')
    with pytest.raises(WorkspaceNotFoundError):
        await store.read_passages(other, 'kb-a', chunk_id='qa1')


@pytest.mark.asyncio
async def test_read_passages_rechecks_visibility_and_storage_mode(text_runtime, database):
    runtime = text_runtime
    store = runtime.ap.rag_runtime_service.text_store
    await seed(runtime, file_id='doc', status='processing')
    await store.upsert(CONTEXT, 'kb-a', ['hit'], ['content'], [{'file_id': 'doc', 'chunk_index': 0}])

    async def assert_hidden():
        for selection in ({'chunk_id': 'hit'}, {'document_id': 'doc'}):
            with pytest.raises(WorkspaceNotFoundError):
                await runtime.read_passages(CONTEXT, **selection)

    for status in ['processing', 'interrupted', 'failed']:
        async with database.begin() as conn:
            await conn.execute(sa.update(File).values(status=status))
        await assert_hidden()
    async with database.begin() as conn:
        await conn.execute(sa.update(File).values(status='completed'))
    for mode in ('legacy', 'vector'):
        runtime.knowledge_base_entity.retrieval_mode = mode
        with pytest.raises(ValueError, match='use search instead'):
            await runtime.read_passages(CONTEXT, document_id='doc')
    runtime.knowledge_base_entity.retrieval_mode = 'full_text'
    assert (await runtime.read_passages(CONTEXT, chunk_id='hit'))['items'][0]['text'] == 'content'
    async with database.begin() as conn:
        await conn.execute(sa.update(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a').values(deleting=True))
    await assert_hidden()
    async with database.begin() as conn:
        await conn.execute(sa.update(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a').values(deleting=False))
        await conn.execute(sa.delete(File).where(File.uuid == 'doc'))
    # The file row disappears before any obsolete index rows are cleaned up.
    await assert_hidden()


@pytest.mark.asyncio
async def test_sqlite_can_upgrade_without_fts5_and_build_index_after_restart(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "optional-fts.db"}')
    try:
        await create_schema(engine)
        await run_alembic_stamp(engine, '0074_drop_workflow_is_enabled')

        def missing_fts(conn, cursor, statement, parameters, context, executemany):
            if 'CREATE VIRTUAL TABLE' in statement:
                raise sa.exc.OperationalError(statement, parameters, Exception('no such module: fts5'))

        sa.event.listen(engine.sync_engine, 'before_cursor_execute', missing_fts)
        await run_alembic_upgrade(engine)
        assert await get_alembic_current(engine) == current_head()
        async with engine.begin() as conn:
            assert not await conn.run_sync(alembic_runner.ensure_sqlite_knowledge_fts)
            assert await conn.scalar(sa.select(sa.func.count()).select_from(KnowledgeBase)) == 3
        sa.event.remove(engine.sync_engine, 'before_cursor_execute', missing_fts)
        async with engine.begin() as conn:
            assert await conn.run_sync(alembic_runner.ensure_sqlite_knowledge_fts)
            assert await conn.run_sync(alembic_runner.ensure_sqlite_knowledge_fts)
    finally:
        await engine.dispose()
