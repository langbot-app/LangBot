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
@pytest.mark.parametrize(
    'start',
    [
        '0070_backfill_plugin_inbound',
        '0071_operation_log_unknown',
        '0072_knowledge_full_text',
        '0073_knowledge_file_names',
        '0074_knowledge_file_versions',
        '0075_knowledge_vector_index',
        '0076_knowledge_retain_originals',
    ],
)
async def test_plugin_and_knowledge_heads_preserve_existing_retrieval(database, start):
    await create_schema(database)
    async with database.begin() as conn:
        await conn.execute(sa.text('ALTER TABLE workspaces DROP COLUMN plugin_activity_observed_since'))
        await conn.execute(sa.text('ALTER TABLE knowledge_bases DROP COLUMN retrieval_mode'))
        await conn.execute(
            sa.update(KnowledgeBase)
            .where(KnowledgeBase.uuid == 'kb-a')
            .values(
                creation_settings={'embedding_model_uuid': 'existing'}, retrieval_settings={'search_type': 'vector'}
            )
        )
    await run_alembic_stamp(database, '0068_session_push_webhooks')
    await run_alembic_upgrade(database, start)
    has_knowledge = start in {
        '0072_knowledge_full_text',
        '0073_knowledge_file_names',
        '0074_knowledge_file_versions',
        '0075_knowledge_vector_index',
        '0076_knowledge_retain_originals',
    }
    if has_knowledge:
        async with database.begin() as conn:
            await conn.execute(
                sa.update(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-b').values(retrieval_mode='full_text')
            )

    for _ in range(2):
        await run_alembic_upgrade(database)
        assert await get_alembic_current(database) == current_head()
    async with database.connect() as conn:
        kb = (await conn.execute(sa.select(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a'))).mappings().one()
        assert kb['retrieval_mode'] == 'legacy' and kb['collection_id'] == 'kb-a'
        assert kb['creation_settings'] == {'embedding_model_uuid': 'existing'}
        assert kb['retrieval_settings'] == {'search_type': 'vector'}
        mode = await conn.scalar(sa.select(KnowledgeBase.retrieval_mode).where(KnowledgeBase.uuid == 'kb-b'))
        assert mode == ('full_text' if has_knowledge else 'legacy')
        assert await conn.scalar(sa.select(Workspace.plugin_activity_observed_since)) is not None


@pytest.mark.asyncio
async def test_text_chunks_follow_document_identity_and_knowledge_base(database):
    from langbot.pkg.rag.service.text_store import TextStore

    await create_schema(database)
    async with database.begin() as conn:
        await conn.execute(sa.text('ALTER TABLE knowledge_bases DROP COLUMN retrieval_mode'))
    await run_alembic_stamp(database, '0071_operation_log_unknown')
    await run_alembic_upgrade(database, '0072_knowledge_full_text')
    await run_alembic_downgrade(database, '0071_operation_log_unknown')
    async with database.connect() as conn:
        assert set(await conn.scalars(sa.select(KnowledgeBase.collection_id))) == {'kb-a', 'kb-b', 'kb-other'}
        assert 'retrieval_mode' not in await conn.run_sync(
            lambda sync: {col['name'] for col in sa.inspect(sync).get_columns('knowledge_bases')}
        )
    await run_alembic_upgrade(database, '0072_knowledge_full_text')
    async with database.begin() as conn:
        assert (await conn.execute(sa.select(KnowledgeBase.retrieval_mode))).scalars().all() == ['legacy'] * 3
        await conn.execute(sa.update(KnowledgeBase).values(retrieval_mode='full_text'))

    ap = SimpleNamespace()
    ap.persistence_mgr = PersistenceManager(ap)
    ap.persistence_mgr.db = SimpleNamespace(get_engine=lambda: database)
    store = TextStore(ap)
    other = ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-b', placement_generation=5)
    docs = ['# 设备手册\n备用钥匙在蓝色柜子中。', '南站发车时间是七点。']
    attrs = [{'file_id': 'doc', 'chunk_index': index, 'text': text} for index, text in enumerate(docs)]
    attrs[0]['_langbot_knowledge_base_uuid'] = 'kb-other'
    await store.upsert(CONTEXT, 'kb-a', ['c1', 'c2'], docs, attrs)
    await store.upsert(CONTEXT, 'kb-other', ['c1'], ['蓝色柜子另一个知识库'])
    await store.upsert(other, 'kb-b', ['c1'], ['蓝色柜子另一个工作空间'])
    hits = await store.search(CONTEXT, 'kb-a', '蓝色柜子在哪？', 5)
    assert [(hit['id'], hit['metadata']['text']) for hit in hits] == [('c1', docs[0])]
    assert hits[0]['metadata']['_langbot_knowledge_base_uuid'] == 'kb-a'
    assert await store.search(other, 'kb-a', '蓝色柜子', 5) == []
    assert await store.search(CONTEXT, 'kb-a', '""" * + ()', 5) == []
    assert await store.get_by_ids(CONTEXT, 'kb-a', ['c1'], {'file_id': 'unknown'}) == {}
    filters = {'$and': [{'file_id': 'doc'}, {'chunk_index': {'$in': [1]}}]}
    items, count = await store.list_chunks(CONTEXT, 'kb-a', filters)
    assert count == 1 and items == [
        {'id': 'c2', 'document': docs[1], 'metadata': {**attrs[1], '_langbot_knowledge_base_uuid': 'kb-a'}}
    ]
    await store.upsert(CONTEXT, 'kb-a', ['c1'], ['新口令 apricot'], [{'file_id': 'doc', 'text': 'Parent'}])
    assert await store.search(CONTEXT, 'kb-a', '蓝色柜子', 5) == []
    assert (await store.search(CONTEXT, 'kb-a', 'apricot', 1))[0]['metadata']['text'] == 'Parent'
    assert await store.delete(CONTEXT, 'kb-a', filters={'file_id': {'$nin': []}}) == 0
    assert await store.delete(CONTEXT, 'kb-a', filters=filters) == 1
    assert await store.delete(CONTEXT, 'kb-a', file_ids=['doc']) == 1
    assert await store.search(CONTEXT, 'kb-a', 'apricot', 1) == []
    assert (await store.list_chunks(other, 'kb-b'))[1] == 1
    async with database.begin() as conn:
        await conn.execute(sa.update(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a').values(deleting=True))
        await conn.execute(sa.delete(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-other'))
    with pytest.raises(WorkspaceNotFoundError):
        await store.upsert(CONTEXT, 'kb-a', ['late'], ['Late write'])
    assert await store.search(CONTEXT, 'kb-other', '柜子', 1) == []


@pytest.mark.asyncio
async def test_host_hybrid_hydrates_chroma_hits_and_preserves_legacy_storage(runtime, database, tmp_path):
    """Use real business database and Chroma indexes with deliberately conflicting rankings."""
    from langbot.pkg.rag.service.runtime import RAGRuntimeService
    from langbot.pkg.vector.mgr import VectorDBManager
    from langbot.pkg.vector.vdbs.chroma import ChromaVectorDatabase

    await run_alembic_stamp(database, '0071_operation_log_unknown')
    await run_alembic_upgrade(database, '0072_knowledge_full_text')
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
        await service.vector_upsert(CONTEXT, 'kb-a', [[1.0, 0.0], [0.0, 1.0]], ['d_0', 'e_0'], meta, docs)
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
    await run_alembic_stamp(database, '0072_knowledge_full_text')
    await run_alembic_upgrade(database, '0073_knowledge_file_names')
    async with database.begin() as conn:
        query = sa.select(File.uuid, File.file_name, File.engine_document_id, File.display_name)
        assert (await conn.execute(query)).one() == (file_id, storage_key, 'old-engine-handle', None)
        await conn.execute(sa.update(File).where(File.uuid == file_id).values(display_name='新手册.md'))
        assert (await conn.execute(query)).one() == (file_id, storage_key, 'old-engine-handle', '新手册.md')
    await run_alembic_downgrade(database, '0072_knowledge_full_text')
    async with database.connect() as conn:
        assert (await conn.execute(sa.select(File.file_name, File.engine_document_id))).one() == (
            storage_key,
            'old-engine-handle',
        )


@pytest.mark.asyncio
async def test_read_passages_returns_ordered_scoped_source_text(runtime, database):
    from langbot.pkg.rag.service.text_store import TextStore

    await run_alembic_stamp(database, '0071_operation_log_unknown')
    await run_alembic_upgrade(database, '0072_knowledge_full_text')
    store = TextStore(runtime.ap)
    runtime.ap.rag_runtime_service = SimpleNamespace(text_store=store)
    runtime.knowledge_base_entity.retrieval_mode = 'legacy'
    with pytest.raises(ValueError, match='use query instead'):
        await runtime.read_passages(CONTEXT, document_id='doc')
    runtime.knowledge_base_entity.retrieval_mode = 'full_text'

    def meta(i, **extra):
        return {'file_id': 'doc', 'chunk_index': i, **extra}

    long = '长' * 4096 + '结尾'
    await store.upsert(
        CONTEXT,
        'kb-a',
        ['last', 'parent', 'qa1', 'qa2', 'first'],
        [long, 'child', 'question1', 'question2', 'first passage'],
        [
            meta(30),
            meta(20, text='parent passage'),
            meta(8, source_chunk='source', text='answer1'),
            meta(8, source_chunk='source', text='answer2'),
            meta(0),
        ],
    )
    # Same anchor in a different collection/Workspace, same position in a different document.
    await store.upsert(CONTEXT, 'kb-other', ['qa2'], ['foreign kb'], [meta(8)])
    other = ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-b', placement_generation=5)
    await store.upsert(other, 'kb-b', ['qa2'], ['foreign workspace'], [meta(8)])
    await store.upsert(CONTEXT, 'kb-a', ['other-doc'], ['unrelated'], [{'file_id': 'other', 'chunk_index': 7}])

    neighbors = await runtime.read_passages(CONTEXT, chunk_id='qa2', window=1)
    assert neighbors == {
        'document_id': 'doc',
        'next_offset': 3,
        'items': [
            {'chunk_id': 'first', 'position': 0, 'text': 'first passage'},
            {'chunk_id': 'qa2', 'position': 8, 'text': 'source'},
            {'chunk_id': 'parent', 'position': 20, 'text': 'parent passage'},
        ],
    }
    first = await runtime.read_passages(CONTEXT, document_id='doc', limit=2)
    assert [item['position'] for item in first['items']] == [0, 8]
    second = await runtime.read_passages(CONTEXT, document_id='doc', offset=first['next_offset'], limit=2)
    assert second['next_offset'] is None and [item['position'] for item in second['items']] == [20, 30]
    clipped = second['items'][1]
    tail = await runtime.read_passages(
        CONTEXT, chunk_id=clipped['chunk_id'], window=0, text_offset=clipped['next_text_offset']
    )
    assert clipped['text'] + tail['items'][0]['text'] == long
    assert 'next_text_offset' not in tail['items'][0]
    assert (await runtime.read_passages(CONTEXT, document_id='doc', offset=100))['items'] == []
    for select in ({'chunk_id': 'absent'}, {'document_id': 'absent'}):
        with pytest.raises(WorkspaceNotFoundError):
            await runtime.read_passages(CONTEXT, **select)
    with pytest.raises(WorkspaceNotFoundError):
        await store.read_passages(other, 'kb-a', chunk_id='qa2')
    async with database.begin() as conn:
        await conn.execute(sa.update(KnowledgeBase).where(KnowledgeBase.uuid == 'kb-a').values(deleting=True))
    with pytest.raises(WorkspaceNotFoundError):
        await runtime.read_passages(CONTEXT, chunk_id='qa2')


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

    await run_alembic_stamp(database, '0071_operation_log_unknown')
    await run_alembic_upgrade(database, '0072_knowledge_full_text')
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

        async def retire(plugin_id, doc_id, kb_id):
            assert doc_id == upload_document_id('neighbor')
            return await service.vector_delete(CONTEXT, kb_id, [doc_id], plugin_id=plugin_id) == 1

        ap.plugin_connector.call_rag_delete_document.side_effect = retire
        await runtime.delete_file(CONTEXT, 'neighbor')
        assert not await service.text_store.search(CONTEXT, 'kb-a', 'neighbor', 5)
        if embedded:
            assert not (await ap.vector_db_mgr.list_by_filter(CONTEXT, 'kb-a'))[1]
            state, _ = await vector_index.prepare(ap, CONTEXT, 'kb-a', False)
            assert state['status'] == 'disabling'
    finally:
        if embedded:
            await ap.vector_db_mgr.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['full_text', 'hybrid'])
async def test_revision_visibility_and_failed_rebuild(runtime, database, tmp_path, mode):
    from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
    from langbot.pkg.rag.service.runtime import RAGRuntimeService
    from langbot.pkg.vector.mgr import VectorDBManager
    from langbot.pkg.vector.vdbs.chroma import ChromaVectorDatabase

    ap = runtime.ap
    await run_alembic_stamp(database, '0071_operation_log_unknown')
    await run_alembic_upgrade(database, '0072_knowledge_full_text')
    ap.rag_runtime_service = service = RAGRuntimeService(ap)
    file = await seed(runtime, status='completed')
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
    await run_alembic_stamp(database, '0073_knowledge_file_names')
    await run_alembic_upgrade(database, '0074_knowledge_file_versions')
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
        await run_alembic_downgrade(database, '0073_knowledge_file_names')
    async with database.begin() as conn:
        if database.dialect.name == 'postgresql':
            await conn.execute(sa.text("SET LOCAL langbot.workspace_uuid = 'workspace-a'"))
        await conn.execute(sa.delete(File).where(File.uuid == 'old'))
        assert not (await conn.execute(sa.select(KnowledgeFileVersion.file_id))).all()
    await run_alembic_downgrade(database, '0073_knowledge_file_names')


@pytest.mark.asyncio
async def test_vector_transition_fences_and_failed_batch(runtime, database, tmp_path, monkeypatch):
    """A live FTS index remains queryable while backfill fails, is retried, and is disabled."""
    from langbot.pkg.rag.knowledge import vector_index as vi
    from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
    from langbot.pkg.rag.service.runtime import RAGRuntimeService
    from langbot.pkg.vector.mgr import VectorDBManager
    from langbot.pkg.vector.vdbs.chroma import ChromaVectorDatabase

    ap = runtime.ap
    await run_alembic_stamp(database, '0071_operation_log_unknown')
    await run_alembic_upgrade(database, '0072_knowledge_full_text')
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
        await service.vector_upsert(
            CONTEXT, 'kb-a', None, ['a', 'b'], [{'file_id': 'one'}, {'file_id': 'two'}], ['first', 'second']
        )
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

    await run_alembic_stamp(database, '0071_operation_log_unknown')
    await run_alembic_upgrade(database, '0072_knowledge_full_text')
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
