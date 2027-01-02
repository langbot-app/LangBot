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
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.content import ContentObject
from langbot.pkg.entity.persistence.skill import SkillVersion
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.persistence.plugin import PluginSetting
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
                    sync,
                    tables=[
                        ContentObject.__table__,
                        SkillVersion.__table__,
                        Artifact.__table__,
                        ArtifactReference.__table__,
                        PluginSetting.__table__,
                        File.__table__,
                    ],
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
    start = await runtime.read_passages(CONTEXT, chunk_id='first', window=1)
    assert [item['position'] for item in start['items']] == [0, 8]
    assert start['next_offset'] == 2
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


@pytest.mark.asyncio
async def test_dual_index_cannot_be_downgraded_to_a_vector_only_reader(database):
    await create_schema(database)
    await run_alembic_stamp(database, '0077_knowledge_file_versions')
    await run_alembic_upgrade(database, '0078_knowledge_vector_index')
    async with database.begin() as conn:
        await conn.execute(sa.update(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a').values(retrieval_mode='hybrid'))
    with pytest.raises(RuntimeError, match='Disable dual vector indexes'):
        await run_alembic_downgrade(database, '0077_knowledge_file_versions')
    assert await get_alembic_current(database) == '0078_knowledge_vector_index'
    async with database.begin() as conn:
        await conn.execute(
            sa.update(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a').values(retrieval_mode='full_text')
        )
    await run_alembic_downgrade(database, '0077_knowledge_file_versions')


@pytest.mark.asyncio
async def test_upgrade_preserves_vector_only_storage_and_prevents_empty_rebuild(runtime, database, tmp_path):
    """A host at 0075 stores vectors and metadata directly, without SQL copies of those passages."""
    from langbot.pkg.rag.knowledge import vector_index
    from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
    from langbot.pkg.rag.service.runtime import RAGRuntimeService
    from langbot.pkg.vector.mgr import VectorDBManager
    from langbot.pkg.vector.vdbs.chroma import ChromaVectorDatabase

    await run_alembic_stamp(database, '0074_drop_workflow_is_enabled')
    await run_alembic_upgrade(database, '0075_knowledge_full_text')
    async with database.begin() as conn:
        await conn.execute(
            sa.update(KnowledgeBase)
            .where(KnowledgeBase.uuid == 'kb-a')
            .values(
                knowledge_engine_plugin_id=LANGRAG_PLUGIN_ID,
                retrieval_mode='vector',
                creation_settings={'embedding_model_uuid': 'original'},
                retrieval_settings={'search_type': 'vector'},
            )
        )
        await conn.execute(sa.text('ALTER TABLE knowledge_bases DROP COLUMN vector_operation'))
        await conn.execute(sa.text('ALTER TABLE knowledge_bases DROP COLUMN vector_index_state'))
        await conn.execute(sa.text('ALTER TABLE knowledge_bases DROP COLUMN retain_originals'))
    ap = runtime.ap
    ap.instance_config = SimpleNamespace(data={'vdb': {'use': 'chroma'}})
    manager = ap.vector_db_mgr = VectorDBManager(ap)
    manager.vector_db = ChromaVectorDatabase(ap, base_path=tmp_path / 'previous')
    try:
        await manager.upsert(CONTEXT, 'kb-a', [[1.0, 0.0]], ['previous'], [{'file_id': 'doc', 'text': 'original'}])
        await run_alembic_upgrade(database)
        service = RAGRuntimeService(ap)
        with pytest.raises(vector_index.VectorIndexConflict, match='Core-indexed'):
            await vector_index.prepare(ap, CONTEXT, 'kb-a', False)
        (hit,) = await service.vector_search(CONTEXT, 'kb-a', [1.0, 0.0], 1)
        assert hit['id'] == 'previous' and hit['metadata']['text'] == 'original'
        assert (await service.vector_list(CONTEXT, 'kb-a'))[1] == 1
        assert (await service.text_store.list_chunks(CONTEXT, 'kb-a'))[1] == 0
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_host_hybrid_hydrates_chroma_hits_and_preserves_legacy_storage(runtime, database, tmp_path):
    """Use real business database and Chroma indexes with deliberately conflicting rankings."""
    from langbot.pkg.rag.service.runtime import RAGRuntimeService
    from langbot.pkg.vector.mgr import VectorDBManager
    from langbot.pkg.vector.vdbs.chroma import ChromaVectorDatabase

    await run_alembic_stamp(database, '0074_drop_workflow_is_enabled')
    await run_alembic_upgrade(database, '0075_knowledge_full_text')
    ap = runtime.ap
    ap.instance_config = SimpleNamespace(data={'vdb': {'use': 'chroma'}})
    manager = ap.vector_db_mgr = VectorDBManager(ap)
    manager.vector_db = ChromaVectorDatabase(ap, base_path=tmp_path / 'chroma')
    service = RAGRuntimeService(ap)
    await ap.persistence_mgr.execute_async(
        sa.update(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a').values(retrieval_mode='hybrid')
    )
    try:
        docs = ['# 星港列车时刻表', '陶瓷寄存柜']
        meta = [{'file_id': 'train', 'text': docs[0]}, {'file_id': 'locker', 'text': docs[1]}]
        for name in ('train', 'locker'):
            await seed(runtime, file_id=name, status='processing')
        await service.vector_upsert(CONTEXT, 'kb-a', [[1.0, 0.0], [0.0, 1.0]], ['d_0', 'e_0'], meta, docs)
        assert not await service.vector_search(CONTEXT, 'kb-a', [0.0, 1.0], 1)
        await ap.persistence_mgr.execute_async(sa.update(File).values(status='completed'))
        stored, total = await manager.list_by_filter(CONTEXT, 'kb-a')
        assert total == 2 and all(not item['document'] and 'text' not in item['metadata'] for item in stored)
        hit = (await service.vector_search(CONTEXT, 'kb-a', [0.0, 1.0], 1))[0]
        assert hit['id'] == 'e_0' and hit['metadata']['_langbot_knowledge_base_uuid'] == 'kb-a'
        hits = await service.vector_search(CONTEXT, 'kb-a', [0.0, 1.0], 1, search_type='hybrid', query_text='星港')
        assert hits[0]['id'] == 'd_0' and hits[0]['metadata']['text'] == docs[0]
        assert hits[0]['metadata']['_langbot_knowledge_base_uuid'] == 'kb-a'
        assert await service.vector_delete(CONTEXT, 'kb-a', file_ids=['train']) == 1
        assert (await service.vector_list(CONTEXT, 'kb-a'))[1] == 1
        assert (await manager.list_by_filter(CONTEXT, 'kb-a'))[1] == 1
        await service.vector_upsert(CONTEXT, 'kb-other', [[1.0, 0.0]], ['old'], meta[:1], docs[:1])
        assert (await service.vector_search(CONTEXT, 'kb-other', [1.0, 0.0], 1))[0]['metadata']['text'] == docs[0]
        assert (await service.text_store.list_chunks(CONTEXT, 'kb-other'))[1] == 0
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_file_display_name_upgrade_keeps_original_storage_identity(database):
    await create_schema(database)
    file_id = 'historic-file'
    storage_key = 'workspace-a/upload_document/legacy/old-guide.md'
    async with database.begin() as conn:
        await conn.execute(
            sa.insert(File).values(
                uuid=file_id,
                workspace_uuid='workspace-a',
                kb_id='kb-a',
                file_name=storage_key,
                engine_document_id='old-engine-handle',
                extension='md',
                status='completed',
            )
        )
        await conn.execute(sa.text('ALTER TABLE knowledge_base_files DROP COLUMN display_name'))
    await run_alembic_stamp(database, '0075_knowledge_full_text')
    await run_alembic_upgrade(database, '0076_knowledge_file_names')
    async with database.begin() as conn:
        query = sa.select(File.uuid, File.file_name, File.engine_document_id, File.display_name)
        assert (await conn.execute(query)).one() == (file_id, storage_key, 'old-engine-handle', None)
        await conn.execute(sa.update(File).where(File.uuid == file_id).values(display_name='新手册.md'))
        assert (await conn.execute(query)).one() == (file_id, storage_key, 'old-engine-handle', '新手册.md')
    await run_alembic_downgrade(database, '0075_knowledge_full_text')
    async with database.connect() as conn:
        assert (await conn.execute(sa.select(File.file_name, File.engine_document_id))).one() == (
            storage_key,
            'old-engine-handle',
        )


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['legacy', 'vector'])
async def test_failed_langrag_vector_upload_cleanup(runtime, database, tmp_path, mode):
    from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
    from langbot.pkg.rag.service.runtime import RAGRuntimeService
    from langbot.pkg.vector.mgr import VectorDBManager
    from langbot.pkg.vector.vdbs.chroma import ChromaVectorDatabase

    async with database.begin() as conn:
        await conn.execute(
            sa.update(KnowledgeBase)
            .where(KnowledgeBase.uuid == 'kb-a')
            .values(knowledge_engine_plugin_id=LANGRAG_PLUGIN_ID, retrieval_mode=mode)
        )
    runtime.knowledge_base_entity.knowledge_engine_plugin_id = LANGRAG_PLUGIN_ID
    runtime.knowledge_base_entity.retrieval_mode = mode
    ap = runtime.ap
    ap.instance_config = SimpleNamespace(data={'vdb': {'use': 'chroma'}})
    manager = ap.vector_db_mgr = VectorDBManager(ap)
    manager.vector_db = ChromaVectorDatabase(ap, base_path=tmp_path / 'vectors')
    service = RAGRuntimeService(ap)

    async def write(name):
        await service.vector_upsert(
            CONTEXT, 'kb-a', [[1.0, 0.0]], [name], [{'file_id': name}], [name], plugin_id=LANGRAG_PLUGIN_ID
        )

    try:
        for name in ['neighbor', 'broken']:
            await seed(runtime, status='processing', file_id=name)
            await write(name)
        await runtime._set_file_status(CONTEXT, 'neighbor', 'completed')
        await runtime._set_file_status(CONTEXT, 'broken', 'failed', engine_document_id='broken')
        ap.plugin_connector.call_rag_delete_document.return_value = False
        with pytest.raises(RuntimeError, match='did not confirm'):
            await runtime.delete_file(CONTEXT, 'neighbor')
        assert (await read_file_row(runtime, 'neighbor'))['status'] == 'completed'

        delete = manager.delete_by_file_id
        manager.delete_by_file_id = AsyncMock(side_effect=RuntimeError('storage offline'))
        with pytest.raises(RuntimeError, match='storage offline'):
            await runtime.delete_file(CONTEXT, 'broken')
        assert (await read_file_row(runtime, 'broken'))['status'] == 'failed'
        manager.delete_by_file_id = delete
        await runtime.delete_file(CONTEXT, 'broken')
        assert await read_file_row(runtime, 'broken') is None
        with pytest.raises(WorkspaceNotFoundError):
            await write('broken')
        items, total = await service.vector_list(CONTEXT, 'kb-a')
        assert total == 1 and items[0]['metadata']['file_id'] == 'neighbor'
        ap.plugin_connector.call_rag_delete_document.assert_awaited_once_with(LANGRAG_PLUGIN_ID, 'neighbor', 'kb-a')
        await seed(runtime, status='interrupted', file_id='unknown')
        with pytest.raises(RuntimeError, match='interrupted'):
            await runtime.delete_file(CONTEXT, 'unknown')
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['full_text', 'hybrid'])
async def test_staged_upload_and_interrupted_cleanup(runtime, database, tmp_path, mode):
    from langbot.pkg.entity.persistence.rag import KnowledgeFileVersion, KnowledgeTextChunk
    from langbot.pkg.rag.knowledge import vector_index
    from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
    from langbot.pkg.rag.service.runtime import RAGRuntimeService
    from langbot.pkg.rag.service.text_store import upload_document_id
    from langbot.pkg.vector.mgr import VectorDBManager
    from langbot.pkg.vector.vdbs.chroma import ChromaVectorDatabase

    await run_alembic_stamp(database, '0074_drop_workflow_is_enabled')
    await run_alembic_upgrade(database, '0075_knowledge_full_text')
    async with database.begin() as conn:
        await conn.run_sync(lambda sync: KnowledgeFileVersion.__table__.create(sync))
        await conn.execute(
            sa.update(KnowledgeBase)
            .where(KnowledgeBase.uuid == 'kb-a')
            .values(knowledge_engine_plugin_id=LANGRAG_PLUGIN_ID, retrieval_mode=mode)
        )
    ap = runtime.ap
    runtime.knowledge_base_entity.knowledge_engine_plugin_id = LANGRAG_PLUGIN_ID
    runtime.knowledge_base_entity.retrieval_mode = mode
    ap.rag_runtime_service = service = RAGRuntimeService(ap)
    embedded = mode == 'hybrid'
    if embedded:
        ap.instance_config = SimpleNamespace(data={'vdb': {'use': 'chroma'}})
        ap.vector_db_mgr = VectorDBManager(ap)
        ap.vector_db_mgr.vector_db = ChromaVectorDatabase(ap, base_path=tmp_path / 'upload-vectors')

    async def write(doc, word):
        await service.vector_upsert(
            CONTEXT,
            'kb-a',
            [[1.0, 0.0]] if embedded else None,
            [doc + '_0'],
            [{'file_id': doc, 'document_id': doc}],
            [word],
        )

    async def ingest(_plugin, request):
        metadata = request['file_object']['metadata']
        assert metadata['extra']['staged_index'] is True
        doc = metadata['document_id']
        word = doc.rsplit(':', 1)[1]
        await write(doc, word)
        assert not await service.text_store.search(CONTEXT, 'kb-a', word, 5)
        assert not await service.text_store.get_by_ids(CONTEXT, 'kb-a', [doc + '_0'])
        if word == 'broken':
            return {'document_id': doc, 'status': 'failed', 'error_message': 'second batch failed'}
        if word == 'abandoned':
            raise ConnectionError('lost acknowledgement')
        return {'document_id': doc, 'status': 'completed', 'metadata': {'markdown': word}}

    ap.plugin_connector.call_rag_ingest.side_effect = ingest
    try:
        await runtime._store_file_task(CONTEXT, await seed(runtime, file_id='neighbor'), Mock())
        source = await read_file_row(runtime, 'neighbor')
        assert (source['status'], source['document_version'], source['engine_document_id']) == (
            'completed',
            1,
            'neighbor',
        )
        assert source['index_generation'] == upload_document_id('neighbor')
        for name, state, reason in [
            ('broken', 'failed', 'second batch'),
            ('abandoned', 'interrupted', 'lost acknowledgement'),
        ]:
            with pytest.raises(Exception, match=reason):
                await runtime._store_file_task(CONTEXT, await seed(runtime, file_id=name), Mock())
            assert (await read_file_row(runtime, name))['status'] == state
            assert not await service.text_store.search(CONTEXT, 'kb-a', name, 5)
            with pytest.raises(WorkspaceNotFoundError):
                await runtime.read_passages(CONTEXT, document_id=name)
            assert (await service.vector_list(CONTEXT, 'kb-a'))[1] == 1
            if embedded:
                assert (await ap.vector_db_mgr.list_by_filter(CONTEXT, 'kb-a'))[1] == 1
                if state == 'interrupted':
                    with pytest.raises(vector_index.VectorIndexConflict, match='interrupted'):
                        await vector_index.prepare(ap, CONTEXT, 'kb-a', False)
            await runtime.delete_file(CONTEXT, name)
            with pytest.raises(WorkspaceNotFoundError):
                await write(upload_document_id(name), 'late')
            with pytest.raises(WorkspaceNotFoundError):
                await service.vector_upsert(
                    CONTEXT,
                    'kb-a',
                    [[1.0, 0.0]] if embedded else None,
                    ['late'],
                    [{'file_id': name}],
                    ['late'],
                    plugin_id=LANGRAG_PLUGIN_ID,
                )
        ap.plugin_connector.call_rag_delete_document.assert_not_called()
        with pytest.raises(WorkspaceNotFoundError, match='generation has changed'):
            await service.vector_delete(CONTEXT, 'kb-a', ['neighbor'], plugin_id=LANGRAG_PLUGIN_ID)
        assert (await service.text_store.search(CONTEXT, 'kb-a', 'neighbor', 5))[0]['metadata']['file_id'] == 'neighbor'
        async with database.begin() as conn:
            assert (await conn.execute(sa.select(KnowledgeTextChunk.document_id))).scalars().all() == ['neighbor']

        counts = []

        async def retire(plugin_id, doc_id, kb_id):
            assert doc_id == upload_document_id('neighbor')
            counts.append(await service.vector_delete(CONTEXT, kb_id, [doc_id], plugin_id=plugin_id))
            if len(counts) == 1:
                raise ConnectionError('lost engine reply after the Host callback')
            return True

        ap.plugin_connector.call_rag_delete_document.side_effect = retire
        with pytest.raises(RuntimeError, match='retained'):
            await runtime.delete_file(CONTEXT, 'neighbor')
        assert (await read_file_row(runtime, 'neighbor'))['status'] == 'completed'
        assert await service.text_store.search(CONTEXT, 'kb-a', 'neighbor', 5)
        if embedded:
            assert (await ap.vector_db_mgr.list_by_filter(CONTEXT, 'kb-a'))[1] == 1
        await runtime.delete_file(CONTEXT, 'neighbor')
        # LangRAG acknowledges both requests. Only the confirming Host transaction deletes rows.
        assert counts == [0, 0]
        assert not await service.text_store.search(CONTEXT, 'kb-a', 'neighbor', 5)
        async with database.begin() as conn:
            assert not (await conn.execute(sa.select(KnowledgeTextChunk.document_id))).all()
        if embedded:
            assert not (await ap.vector_db_mgr.list_by_filter(CONTEXT, 'kb-a'))[1]
            state, _ = await vector_index.prepare(ap, CONTEXT, 'kb-a', False)
            assert state['status'] == 'disabling'
    finally:
        if embedded:
            await ap.vector_db_mgr.shutdown()


@pytest_asyncio.fixture
async def hybrid_file(runtime, database):
    from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
    from langbot.pkg.rag.service.runtime import RAGRuntimeService
    from langbot.pkg.rag.service.text_store import draft_document_id

    await run_alembic_stamp(database, '0074_drop_workflow_is_enabled')
    await run_alembic_upgrade(database, '0075_knowledge_full_text')
    ap = runtime.ap
    ap.rag_runtime_service = service = RAGRuntimeService(ap)
    file = await seed(runtime, status='processing')
    runtime.knowledge_base_entity.knowledge_engine_plugin_id = LANGRAG_PLUGIN_ID
    runtime.knowledge_base_entity.retrieval_mode = 'hybrid'
    await ap.persistence_mgr.execute_async(
        sa.update(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a').values(retrieval_mode='hybrid')
    )
    return service, file, draft_document_id(file.uuid)


@pytest.mark.asyncio
@pytest.mark.parametrize('retained', [False, True])
async def test_read_passages_across_publication(runtime, hybrid_file, monkeypatch, retained):
    from langbot.pkg.persistence.tenant_uow import TenantUnitOfWork
    from langbot.pkg.rag.knowledge.incremental import Revision

    service, file, draft = hybrid_file
    db = runtime.ap.persistence_mgr
    for doc, ids, texts in (
        (file.uuid, ['hit', 'next'], ['A' * 4096 + 'Friday', 'old neighbor']),
        (draft, ['replacement', 'new'], ['B' * 4096 + 'Thursday', 'new neighbor']),
    ):
        await service.text_store.upsert(
            CONTEXT, 'kb-a', ids, texts, [{'file_id': doc, 'chunk_index': i} for i in range(2)]
        )
    await db.execute_async(sa.update(File).values(status='completed'))
    first = (await runtime.read_passages(CONTEXT, chunk_id='hit', window=0))['items'][0]

    async def publish():
        revision = Revision(draft, None, retained={'hit': 2}, total=3) if retained else draft
        async with db.tenant_write_uow(CONTEXT.workspace_uuid, operation='knowledge'):
            await runtime.publish_markdown_index(CONTEXT, file, revision)

    execute = TenantUnitOfWork.execute

    async def publish_after_first_read(uow, statement):
        monkeypatch.setattr(TenantUnitOfWork, 'execute', execute)
        result = await execute(uow, statement)
        # A separate task owns its own transaction and commits before the reader resumes.
        await asyncio.create_task(publish())
        return result

    monkeypatch.setattr(TenantUnitOfWork, 'execute', publish_after_first_read)
    tail = await runtime.read_passages(CONTEXT, chunk_id='hit', window=0, text_offset=first['next_text_offset'])
    assert tail['items'] == [{'chunk_id': 'hit', 'position': 0, 'text': 'Friday'}]
    assert tail['next_offset'] == 1
    if retained:
        moved = await runtime.read_passages(CONTEXT, chunk_id='hit', window=1)
        assert [item['chunk_id'] for item in moved['items']] == ['new', 'hit']
        assert moved['items'][1]['position'] == 2
        assert moved['next_offset'] is None
    else:
        with pytest.raises(WorkspaceNotFoundError):
            await runtime.read_passages(CONTEXT, chunk_id='hit')


@pytest.mark.asyncio
async def test_hybrid_search_refills_vector_hits_independently_of_text_hits(runtime, hybrid_file):
    service, file, _ = hybrid_file
    ap = runtime.ap
    await service.text_store.upsert(
        CONTEXT,
        'kb-a',
        [f'text_{i}' for i in range(20)] + ['vector'],
        ['ships'] * 20 + ['pickup'],
        [{'file_id': file.uuid}] * 21,
    )
    await ap.persistence_mgr.execute_async(sa.update(File).values(status='completed'))

    async def vector_hits(*, limit, **kwargs):
        ids = [f'retired_{i}' for i in range(20)] + ['vector']
        return [{'metadata': {'uuid': key}} for key in ids[:limit]]

    ap.vector_db_mgr = SimpleNamespace(search=vector_hits)
    hits = await service.vector_search(
        CONTEXT, 'kb-a', [1.0, 0.0], 2, search_type='hybrid', query_text='ships', vector_weight=0.7
    )
    assert [hit['id'] for hit in hits] == ['vector', 'text_0']


@pytest.mark.asyncio
async def test_hybrid_search_sees_one_revision_across_publication(runtime, hybrid_file, monkeypatch):
    from contextlib import asynccontextmanager

    service, file, generation = hybrid_file
    ap = runtime.ap
    for doc, day in [(file.uuid, 'Friday'), (generation, 'Thursday')]:
        await service.text_store.upsert(
            CONTEXT,
            'kb-a',
            [f'{doc}_{i}' for i in range(3)],
            [f'ships {day}', f'pickup {day}', 'ships elsewhere'],
            [{'file_id': doc, 'chunk_index': i} for i in range(3)],
        )
    await ap.persistence_mgr.execute_async(sa.update(File).values(status='completed'))

    read = ap.persistence_mgr.tenant_uow

    @asynccontextmanager
    async def publish_after_read(workspace):
        monkeypatch.setattr(ap.persistence_mgr, 'tenant_uow', read)
        async with read(workspace) as uow:
            yield uow
        async with ap.persistence_mgr.tenant_write_uow(workspace, operation='knowledge'):
            await runtime.publish_markdown_index(CONTEXT, file, generation)

    async def vector_hits(**kwargs):
        # Commit immediately after the first SQL read following vector retrieval.
        monkeypatch.setattr(ap.persistence_mgr, 'tenant_uow', publish_after_read)
        return [{'metadata': {'uuid': f'{doc}_{i}'}} for doc in (file.uuid, generation) for i in (2, 1)]

    ap.vector_db_mgr = SimpleNamespace(search=AsyncMock(side_effect=vector_hits))

    async def search():
        hits = await service.vector_search(
            CONTEXT,
            'kb-a',
            [1.0, 0.0],
            2,
            filters={'chunk_index': {'$lt': 2}},
            search_type='hybrid',
            query_text='ships',
            vector_weight=0.7,
        )
        return [hit['metadata']['text'] for hit in hits]

    assert await search() == ['pickup Friday', 'ships Friday']
    assert (await read_file_row(runtime))['index_generation'] == generation
    ap.vector_db_mgr.search.side_effect = None
    ap.vector_db_mgr.search.return_value = [{'metadata': {'uuid': f'{generation}_1'}}]
    assert await search() == ['pickup Thursday', 'ships Thursday']


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['full_text', 'hybrid'])
async def test_revision_visibility_and_failed_rebuild(runtime, database, tmp_path, mode):
    from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
    from langbot.pkg.rag.service.runtime import RAGRuntimeService
    from langbot.pkg.vector.mgr import VectorDBManager
    from langbot.pkg.vector.vdbs.chroma import ChromaVectorDatabase

    ap = runtime.ap
    await run_alembic_stamp(database, '0074_drop_workflow_is_enabled')
    await run_alembic_upgrade(database, '0075_knowledge_full_text')
    ap.rag_runtime_service = service = RAGRuntimeService(ap)
    file = await seed(runtime, status='processing')
    await seed(runtime, status='processing', file_id='sibling')
    runtime.knowledge_base_entity.knowledge_engine_plugin_id = LANGRAG_PLUGIN_ID
    runtime.knowledge_base_entity.retrieval_mode = mode
    await ap.persistence_mgr.execute_async(
        sa.update(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a').values(retrieval_mode=mode)
    )
    if mode == 'hybrid':
        ap.instance_config = SimpleNamespace(data={'vdb': {'use': 'chroma'}})
        ap.vector_db_mgr = VectorDBManager(ap)
        ap.vector_db_mgr.vector_db = ChromaVectorDatabase(ap, base_path=tmp_path / 'vectors')
    store = service.text_store

    async def upsert(doc_id, text, vector, count=1):
        await service.vector_upsert(
            CONTEXT,
            'kb-a',
            [vector] * count if mode == 'hybrid' else None,
            [f'{doc_id}_{i}' for i in range(count)],
            [{'document_id': doc_id, 'file_id': doc_id, 'chunk_index': i} for i in range(count)],
            [text] * count,
        )

    async def ingest(_plugin, request):
        doc_id = request['file_object']['metadata']['document_id']
        text = request['parsed_content']['text']
        await upsert(doc_id, text, [1.0, 0.0])
        if text == 'failure':
            return {'document_id': doc_id, 'status': 'failed', 'error_message': 'second batch failed'}
        return {'document_id': doc_id, 'status': 'completed'}

    try:
        await upsert(file.uuid, 'yesterday', [0.1, 0.9], count=2)
        await upsert('sibling', 'neighbor', [0.0, 1.0])
        await ap.persistence_mgr.execute_async(sa.update(File).values(status='completed'))
        ap.plugin_connector.call_rag_ingest.side_effect = ingest
        with pytest.raises(ValueError, match='second batch failed'):
            await runtime.stage_markdown_index(CONTEXT, file, 'failure')
        gen = await runtime.stage_markdown_index(CONTEXT, file, 'tomorrow')
        for hidden in ('tomorrow', 'failure'):
            assert not await store.search(CONTEXT, 'kb-a', hidden, 10)
        assert (await runtime.read_passages(CONTEXT, document_id=file.uuid))['items'][0]['text'] == 'yesterday'
        if mode == 'hybrid':
            assert (await service.vector_search(CONTEXT, 'kb-a', [1.0, 0.0], 1))[0]['metadata']['text'] == 'yesterday'
        async with ap.persistence_mgr.tenant_write_uow(CONTEXT.workspace_uuid, operation='knowledge'):
            await runtime.publish_markdown_index(CONTEXT, file, gen)
        # A lost commit acknowledgement must not allow a retry to discard the published index.
        await runtime.discard_markdown_index(CONTEXT, gen)
        await runtime.discard_markdown_index(CONTEXT, file.uuid)
        assert not await store.search(CONTEXT, 'kb-a', 'yesterday', 10)
        assert (await store.search(CONTEXT, 'kb-a', 'neighbor', 1))[0]['id'] == 'sibling_0'
        assert (await runtime.read_passages(CONTEXT, document_id=file.uuid))['items'] == [
            {'chunk_id': f'{gen}_0', 'position': 0, 'text': 'tomorrow'}
        ]
        with pytest.raises(WorkspaceNotFoundError):
            await runtime.read_passages(CONTEXT, chunk_id=f'{file.uuid}_1')
        if mode == 'hybrid':
            (hit,) = await service.vector_search(CONTEXT, 'kb-a', [1.0, 0.0], 1, filters={'file_id': file.uuid})
            assert hit['metadata']['file_id'] == file.uuid and hit['metadata']['text'] == 'tomorrow'
            assert (await ap.vector_db_mgr.list_by_filter(CONTEXT, 'kb-a'))[1] == 2
        blank = await runtime.stage_markdown_index(CONTEXT, file, '')
        async with ap.persistence_mgr.tenant_write_uow(CONTEXT.workspace_uuid, operation='knowledge'):
            await runtime.publish_markdown_index(CONTEXT, file, blank)
        await runtime.discard_markdown_index(CONTEXT, gen)
        assert not (await runtime.read_passages(CONTEXT, document_id=file.uuid))['items']
        assert (await store.list_chunks(CONTEXT, 'kb-a'))[1] == 1
        await service.vector_delete(CONTEXT, 'kb-a', file_ids=['sibling'])
        assert not (await runtime.read_passages(CONTEXT, document_id=file.uuid))['items']
    finally:
        if mode == 'hybrid':
            await ap.vector_db_mgr.shutdown()


@pytest.mark.asyncio
async def test_markdown_version_migration_preserves_files_and_enforces_ownership(database):
    from langbot.pkg.entity.persistence.rag import KnowledgeFileVersion

    await create_schema(database)
    async with database.begin() as conn:
        await conn.execute(
            sa.insert(File).values(uuid='old', workspace_uuid='workspace-a', kb_id='kb-a', file_name='old.md')
        )
        await conn.execute(sa.text('ALTER TABLE knowledge_base_files DROP COLUMN document_version'))
        await conn.execute(sa.text('ALTER TABLE knowledge_base_files DROP COLUMN index_generation'))
    await run_alembic_stamp(database, '0076_knowledge_file_names')
    await run_alembic_upgrade(database, '0077_knowledge_file_versions')
    async with database.begin() as conn:
        if database.dialect.name == 'postgresql':
            assert (
                await conn.execute(
                    sa.text(
                        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = 'knowledge_file_versions'::regclass"
                    )
                )
            ).one() == (True, True)
            await conn.execute(sa.text("SET LOCAL langbot.workspace_uuid = 'workspace-a'"))
        assert (await conn.execute(sa.select(File.file_name, File.document_version, File.index_generation))).one() == (
            'old.md',
            0,
            None,
        )
        await conn.execute(
            sa.insert(KnowledgeFileVersion).values(
                workspace_uuid='workspace-a', file_id='old', version=1, markdown='old'
            )
        )
    with pytest.raises(sa.exc.DBAPIError):
        async with database.begin() as conn:
            if database.dialect.name == 'postgresql':
                await conn.execute(sa.text("SET LOCAL langbot.workspace_uuid = 'workspace-b'"))
            await conn.execute(
                sa.insert(KnowledgeFileVersion).values(
                    workspace_uuid='workspace-b', file_id='old', version=2, markdown='other'
                )
            )
    with pytest.raises(RuntimeError, match='before downgrade'):
        await run_alembic_downgrade(database, '0076_knowledge_file_names')
    async with database.begin() as conn:
        if database.dialect.name == 'postgresql':
            await conn.execute(sa.text("SET LOCAL langbot.workspace_uuid = 'workspace-a'"))
        await conn.execute(sa.delete(File).where(File.uuid == 'old'))
        assert not (await conn.execute(sa.select(KnowledgeFileVersion.file_id))).all()
    await run_alembic_downgrade(database, '0076_knowledge_file_names')


@pytest.mark.asyncio
async def test_vector_transition_fences_and_failed_batch(runtime, database, tmp_path, monkeypatch):
    """A live FTS index remains queryable while backfill fails, is retried, and is disabled."""
    from langbot.pkg.rag.knowledge import vector_index as vi
    from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
    from langbot.pkg.rag.service.runtime import RAGRuntimeService
    from langbot.pkg.vector.mgr import VectorDBManager
    from langbot.pkg.vector.vdbs.chroma import ChromaVectorDatabase

    ap = runtime.ap
    await run_alembic_stamp(database, '0074_drop_workflow_is_enabled')
    await run_alembic_upgrade(database, '0075_knowledge_full_text')
    ap.instance_config = SimpleNamespace(data={'vdb': {'use': 'chroma'}})
    manager = ap.vector_db_mgr = VectorDBManager(ap)
    manager.vector_db = ChromaVectorDatabase(ap, base_path=tmp_path / 'p3')
    service = ap.rag_runtime_service = RAGRuntimeService(ap)
    await ap.persistence_mgr.execute_async(
        sa.update(KnowledgeBase)
        .where(KnowledgeBase.uuid == 'kb-a')
        .values(retrieval_mode='full_text', knowledge_engine_plugin_id=LANGRAG_PLUGIN_ID)
    )
    monkeypatch.setattr(vi.capabilities, 'embedding_model', AsyncMock(return_value='model'))
    monkeypatch.setattr(vi, '_BATCH_SIZE', 1)
    entered, release = asyncio.Event(), asyncio.Event()

    async def embed(context, model, texts):
        if texts == ['second']:
            entered.set()
            await release.wait()
            raise RuntimeError('test provider refused second batch')
        return [[0.5, 1.0]]

    monkeypatch.setattr(vi.capabilities, 'invoke_embedding', embed)
    try:
        for name in ('one', 'two'):
            await seed(runtime, file_id=name, status='processing')
        await service.vector_upsert(
            CONTEXT, 'kb-a', None, ['a', 'b'], [{'file_id': 'one'}, {'file_id': 'two'}], ['first', 'second']
        )
        await ap.persistence_mgr.execute_async(sa.update(File).values(status='completed'))
        initial = await service.vector_list(CONTEXT, 'kb-a')
        state, token = await vi.prepare(ap, CONTEXT, 'kb-a', True, 'model')
        assert state['status'] == 'enabling' and not state['enabled'] and state['total'] == 2
        job = asyncio.create_task(vi.run(ap, CONTEXT, 'kb-a', token))
        try:
            await asyncio.wait_for(entered.wait(), timeout=20)
            assert (await vi.status(ap, CONTEXT, 'kb-a'))['processed'] == 1
            assert (await vi.prepare(ap, CONTEXT, 'kb-a', True, 'model'))[1] is None
            with pytest.raises(vi.VectorIndexConflict):
                await vi.prepare(ap, CONTEXT, 'kb-a', False)
            with pytest.raises(vi.VectorIndexConflict):
                await service.vector_delete(CONTEXT, 'kb-a', file_ids=['one'])
            with pytest.raises(vi.VectorIndexConflict):
                await service.vector_upsert(CONTEXT, 'kb-a', None, ['c'], [{'file_id': 'unexpected'}], ['ignored'])
            assert (await service.vector_search(CONTEXT, 'kb-a', [], 1, query_text='second'))[0]['id'] == 'b'
        finally:
            release.set()
            with pytest.raises(RuntimeError, match='test provider'):
                await job
        assert not manager.vector_db.client.list_collections()
        assert (await vi.status(ap, CONTEXT, 'kb-a'))['status'] == 'failed'
        monkeypatch.setattr(vi.capabilities, 'invoke_embedding', AsyncMock(return_value=[[1.0, 0.25, 0.125]]))
        _, retry = await vi.prepare(ap, CONTEXT, 'kb-a', True, 'model')
        await vi.run(ap, CONTEXT, 'kb-a', retry)
        assert (await vi.status(ap, CONTEXT, 'kb-a'))['enabled']
        assert (await manager.list_by_filter(CONTEXT, 'kb-a'))[1] == 2
        _, disable = await vi.prepare(ap, CONTEXT, 'kb-a', False)
        assert (await service.vector_search(CONTEXT, 'kb-a', [], 1, query_text='first'))[0]['id'] == 'a'
        await vi.run(ap, CONTEXT, 'kb-a', disable)
        assert not manager.vector_db.client.list_collections()
        assert (await vi.status(ap, CONTEXT, 'kb-a'))['status'] == 'idle'
        # An already admitted provider read reaching the physical backend late cannot recreate the collection.
        assert await manager.search(CONTEXT, 'kb-a', [0.5, 1.0, 0.125], 1) == []
        assert not manager.vector_db.client.list_collections()
        assert await service.vector_list(CONTEXT, 'kb-a') == initial
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_interrupted_vector_index_worker_loses_its_fence(runtime, database, monkeypatch):
    from langbot.pkg.rag.knowledge import vector_index as vi
    from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID

    await run_alembic_stamp(database, '0074_drop_workflow_is_enabled')
    await run_alembic_upgrade(database, '0075_knowledge_full_text')
    ap = runtime.ap
    ap.vector_db_mgr = SimpleNamespace(enabled=True, delete_collection=AsyncMock())
    await ap.persistence_mgr.execute_async(
        sa.update(KnowledgeBase)
        .where(KnowledgeBase.uuid == 'kb-a')
        .values(retrieval_mode='full_text', knowledge_engine_plugin_id=LANGRAG_PLUGIN_ID)
    )
    monkeypatch.setattr(vi.capabilities, 'embedding_model', AsyncMock(return_value='model'))
    _, first = await vi.prepare(ap, CONTEXT, 'kb-a', True, 'model')
    with monkeypatch.context() as patch:
        patch.setattr(vi, '_LEASE_SECONDS', -1)
        assert (await vi.status(ap, CONTEXT, 'kb-a'))['status'] == 'failed'
    _, second = await vi.prepare(ap, CONTEXT, 'kb-a', True, 'model')
    with pytest.raises(vi.VectorIndexConflict):
        await vi.run(ap, CONTEXT, 'kb-a', first)
    assert (await vi.status(ap, CONTEXT, 'kb-a'))['status'] == 'enabling'
    ap.vector_db_mgr.delete_collection.assert_not_awaited()
    await vi.run(ap, CONTEXT, 'kb-a', second)
    assert (await vi.status(ap, CONTEXT, 'kb-a'))['enabled']


@pytest.mark.asyncio
async def test_incremental_mixed_generation_publication_and_removal(runtime, hybrid_file, tmp_path, monkeypatch):
    """Move a passage, replace another and publish only the changed Chroma/FTS rows."""
    from langbot.pkg.rag.knowledge import incremental
    from langbot.pkg.rag.knowledge.vector_index import VectorIndexConflict
    from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
    from langbot.pkg.rag.service.text_store import draft_document_id
    from langbot.pkg.vector.mgr import VectorDBManager
    from langbot.pkg.vector.vdbs.chroma import ChromaVectorDatabase

    service, file, initial = hybrid_file
    ap = runtime.ap
    ap.instance_config = SimpleNamespace(data={'vdb': {'use': 'chroma'}})
    manager = ap.vector_db_mgr = VectorDBManager(ap)
    manager.vector_db = ChromaVectorDatabase(ap, base_path=tmp_path / 'incremental')
    signature = AsyncMock(return_value='space-A')
    monkeypatch.setattr(incremental, 'embedding_signature', signature)
    kb = runtime.knowledge_base_entity

    async def put(generation, index, text, vector):
        await service.vector_upsert(
            CONTEXT,
            'kb-a',
            [vector],
            [f'{generation}_{index}'],
            [
                {
                    'file_id': generation,
                    'document_id': generation,
                    'chunk_index': index,
                    'document_name': file.file_name,
                    'index_type': 'chunk',
                }
            ],
            [text],
        )

    async def publish(revision):
        async with ap.persistence_mgr.tenant_write_uow(CONTEXT.workspace_uuid, operation='knowledge'):
            return await runtime.publish_markdown_index(CONTEXT, file, revision)

    async def passages():
        items = (await runtime.read_passages(CONTEXT, document_id=file.uuid))['items']
        return [(x['chunk_id'], x['text']) for x in items]

    try:
        await put(initial, 0, 'first', [1.0, 0.0])
        await put(initial, 1, 'obsolete', [0.0, 1.0])
        await put(initial, 2, 'last', [0.8, 0.2])
        await publish(incremental.Revision(initial, 'space-A'))
        await ap.persistence_mgr.execute_async(
            sa.update(File).where(File.uuid == file.uuid).values(status='completed', document_version=1)
        )
        file = File(**await read_file_row(runtime))
        ids, manifest, _ = await incremental.previous_chunks(ap, CONTEXT, kb, file, 'space-A')
        assert ids == [f'{initial}_{i}' for i in range(3)] and all(digest for digest, size in manifest)
        assert await incremental.previous_chunks(ap, CONTEXT, kb, file, 'space-B') == ([], [], {})
        draft = draft_document_id(file.uuid)
        await put(draft, 1, 'replacement', [0.0, 1.0])
        revision = incremental.Revision(draft, 'space-A')
        incremental.reuse_plan(
            revision, {'chunks_created': 3, 'metadata': {'reused_chunks': [[2, 0, 1], [0, 2, 1]]}}, ids, manifest
        )
        assert await passages() == list(zip(ids, ['first', 'obsolete', 'last'], strict=True))
        # An incomplete worker result and a change of embedding space must both roll back.
        revision.total = 4
        with pytest.raises(ValueError, match='Incomplete'):
            await publish(revision)
        revision.total = 3
        signature.return_value = 'space-B'
        with pytest.raises(VectorIndexConflict, match='Embedding configuration changed'):
            await publish(revision)
        signature.return_value = 'space-A'
        assert [text for _, text in await passages()] == ['first', 'obsolete', 'last']
        retired = await publish(revision)
        assert retired.ids == [ids[1]]
        await runtime.discard_markdown_index(CONTEXT, retired)
        await runtime.discard_markdown_index(CONTEXT, initial)
        assert await passages() == [(ids[2], 'last'), (f'{draft}_1', 'replacement'), (ids[0], 'first')]
        # Existing LangRAG releases derive neighbor IDs from the visible
        # generation and logical position. Only this lookup receives aliases.
        for filters in (
            {'file_id': file.uuid, 'chunk_index': {'$in': [0, 2]}},
            {'$and': [{'file_id': file.uuid}, {'chunk_index': {'$in': [0, 2]}}]},
        ):
            adjacent, count = await service.vector_list(CONTEXT, 'kb-a', filters, plugin_id=LANGRAG_PLUGIN_ID)
            assert count == 2
            assert [(item['id'], item['document']) for item in adjacent] == [
                (f'{draft}_0', 'last'),
                (f'{draft}_2', 'first'),
            ]
            plain, _ = await service.vector_list(CONTEXT, 'kb-a', filters)
            assert [item['id'] for item in plain] == [ids[2], ids[0]]
        hits = await service.vector_search(CONTEXT, 'kb-a', [], 1, search_type='full_text', query_text='first')
        assert hits[0]['id'] == ids[0]
        assert hits[0]['metadata']['index_generation'] == draft
        assert hits[0]['metadata']['chunk_index'] == 2

        assert not await service.text_store.search(CONTEXT, 'kb-a', 'obsolete', 10)
        for query, expected in [([1.0, 0.0], 'first'), ([0.0, 1.0], 'replacement')]:
            hits = await service.vector_search(CONTEXT, 'kb-a', query, 1, filters={'file_id': file.uuid})
            assert hits[0]['metadata']['text'] == expected
            assert incremental.SIGNATURE not in hits[0]['metadata']
            assert hits[0]['metadata']['index_generation'] == draft
        assert (await manager.list_by_filter(CONTEXT, 'kb-a'))[1] == 3
        with pytest.raises(WorkspaceNotFoundError, match='generation has changed'):
            await service.vector_delete(CONTEXT, 'kb-a', [initial], plugin_id=LANGRAG_PLUGIN_ID)
        with pytest.raises(WorkspaceNotFoundError, match='generation has changed'):
            await service.vector_delete(CONTEXT, 'kb-a', filters={'file_id': {'$eq': initial}})
        with pytest.raises(ValueError, match='positive file_id'):
            await service.vector_delete(CONTEXT, 'kb-a', filters={'file_id': {'$ne': file.uuid}})
        assert (await manager.list_by_filter(CONTEXT, 'kb-a'))[1] == 3
        # A missing backing vector cannot be silently reused even when its SQL row remains.
        await manager.retire_chunks(CONTEXT, 'kb-a', [ids[0]])
        file = File(**await read_file_row(runtime))
        _, manifest, _ = await incremental.previous_chunks(ap, CONTEXT, kb, file, 'space-A')
        assert [bool(digest) for digest, _ in manifest] == [True, True, False]
        assert (
            await service.vector_delete(
                CONTEXT, 'kb-a', filters={'file_id': {'$in': [draft]}}, plugin_id=LANGRAG_PLUGIN_ID
            )
            == 3
        )
        assert (await manager.list_by_filter(CONTEXT, 'kb-a'))[1] == 0
        assert (await service.vector_list(CONTEXT, 'kb-a'))[1] == 0
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_incremental_file_search_retries_a_concurrent_publication(runtime, hybrid_file):
    service, file, generation = hybrid_file
    ap = runtime.ap
    for doc, text in [(file.uuid, 'old'), (generation, 'new')]:
        await service.text_store.upsert(CONTEXT, 'kb-a', [f'{doc}_0'], [text], [{'file_id': doc, 'chunk_index': 0}])
    await ap.persistence_mgr.execute_async(sa.update(File).values(status='completed'))

    async def vector_search(**kwargs):
        physical = kwargs['filter']['file_id']
        if physical == file.uuid:
            async with ap.persistence_mgr.tenant_write_uow(CONTEXT.workspace_uuid, operation='knowledge'):
                await runtime.publish_markdown_index(CONTEXT, file, generation)
        return [{'metadata': {'uuid': f'{physical}_0'}, 'distance': 0.1}]

    ap.vector_db_mgr = SimpleNamespace(search=AsyncMock(side_effect=vector_search))
    hits = await service.vector_search(CONTEXT, 'kb-a', [1.0], 1, filters={'file_id': {'$in': [file.uuid]}})
    assert [hit['metadata']['text'] for hit in hits] == ['new']
    assert ap.vector_db_mgr.search.await_count == 2
