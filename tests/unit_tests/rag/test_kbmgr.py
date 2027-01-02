"""Exercise the knowledge manager against SQLite and a local Knowledge Engine."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import random
import re
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from langbot.pkg.core.app import Application
from langbot.pkg.core.taskmgr import TaskContext
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase
from langbot.pkg.persistence.mgr import PersistenceMode
from langbot.pkg.plugin.errors import PluginNotInstalledError
from langbot.pkg.rag.knowledge import document_images
from langbot.pkg.rag.knowledge.kbmgr import RuntimeKnowledgeBase
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from langbot.pkg.workspace.startup import StartupData
from langbot.pkg.workspace.entities import WorkspaceExecutionBinding
from langbot.pkg.workspace.errors import WorkspaceInvariantError, WorkspaceNotFoundError
from tests.utils.knowledge_service import CONTEXT as A, ENGINE, KnowledgeEngines, knowledge_service

B = replace(A, workspace_uuid='00000000-0000-0000-0000-00000000000b')


class Engines(KnowledgeEngines):
    """The plugin owns collection callbacks and receives the final retrieval request."""

    def __init__(self):
        super().__init__()
        self.deleted = []
        self.removed_files = []
        self.ingested = []
        self.requests = []
        self.delete_error = None

    async def rag_on_kb_delete(self, plugin, key):
        self.deleted.append((plugin, key))
        if self.delete_error:
            raise self.delete_error

    async def call_rag_retrieve(self, plugin, request, *, context):
        self.requests.append((context, plugin, request))
        return {
            'results': [
                {
                    'id': request['query'],
                    'content': [{'type': 'text', 'text': 'hello'}],
                    'metadata': request['retrieval_settings'],
                    'distance': 0.2,
                }
            ]
        }

    async def call_rag_delete_document(self, plugin, document, kb):
        self.removed_files.append((plugin, document, kb))
        return True

    async def call_rag_ingest(self, plugin, request):
        self.ingested.append((plugin, request))
        return {'status': 'completed', 'document_id': request['file_object']['metadata']['document_id']}


@pytest.fixture
async def app():
    async with knowledge_service() as service:
        app = service.ap
        app.plugin_connector = Engines()
        app.purged = []

        async def purge(context, key):
            app.purged.append((context, key))

        async def binding(workspace_uuid, *, expected_generation=A.placement_generation):
            return replace(A, workspace_uuid=workspace_uuid, placement_generation=expected_generation)

        app.vector_db_mgr.delete_collection = purge
        app.workspace_service.get_execution_binding = binding
        yield app


async def create(app, context=A, *, engine=ENGINE, config=None, **kwargs):
    return await app.rag_mgr.create_knowledge_base(context, 'Manual', engine, config or {}, **kwargs)


async def add_file(app, key, *, status='completed', **values):
    await app.persistence_mgr.execute_async(
        sa.insert(File).values(
            uuid='doc',
            workspace_uuid=A.workspace_uuid,
            kb_id=key,
            file_name='doc.md',
            extension='md',
            status=status,
            **values,
        )
    )


async def file_status(app):
    async with app.persistence_mgr.get_db_engine().connect() as con:
        return (await con.execute(sa.select(File.status).where(File.uuid == 'doc'))).scalar_one_or_none()


def loaded_count(manager):
    # A lookup revalidates the cache. Observe Core's resource count before that read.
    core = Application()
    core.rag_mgr = manager
    return core.get_runtime_resource_stats()['runtimes']['knowledge_bases']


async def test_ready_and_draft_lifecycle_across_workspaces_and_restart(app):
    manager = app.rag_mgr
    engine = app.plugin_connector
    first = await create(app, config={'model': 'one'})
    draft = await create(app, initialize=False)
    second = await create(app, B)
    assert first.workspace_uuid == A.workspace_uuid and first.retrieval_mode == 'legacy'
    assert first.creation_settings == {'model': 'one'} and first.retrieval_settings == {}
    assert not (await manager.get_knowledge_base_details(A, draft.uuid))['initialized']
    assert {row['uuid'] for row in await manager.get_all_knowledge_base_details(A)} == {first.uuid, draft.uuid}
    assert await manager.get_knowledge_base_details(B, first.uuid) is None
    assert await manager.get_knowledge_base_by_uuid(A, draft.uuid) is None
    await manager.remove_knowledge_base_from_runtime(B, first.uuid)
    assert await manager.get_knowledge_base_by_uuid(B, first.uuid) is None
    assert await manager.get_knowledge_base_by_uuid(A, first.uuid) is not None

    await manager.initialize()
    assert loaded_count(manager) == 2
    for context, key in [(A, first.uuid), (B, second.uuid)]:
        runtime = await manager.get_knowledge_base_by_uuid(context, key)
        assert (runtime.get_uuid(), runtime.get_name(), runtime.get_knowledge_engine_plugin_id()) == (
            key,
            'Manual',
            ENGINE,
        )
    assert engine.created == [(ENGINE, first.uuid, {'model': 'one'}), (ENGINE, second.uuid, {})]
    assert await manager.get_knowledge_base_by_uuid(A, draft.uuid) is None
    await manager.delete_knowledge_base(A, draft.uuid)
    with pytest.raises(WorkspaceNotFoundError):
        await manager.delete_knowledge_base(B, first.uuid)
    await manager.delete_knowledge_base(A, first.uuid)
    assert engine.deleted == [(ENGINE, first.uuid)]
    assert loaded_count(manager) == 1
    assert await manager.get_knowledge_base_by_uuid(A, first.uuid) is None
    assert await manager.get_knowledge_base_by_uuid(B, second.uuid) is not None


async def test_failed_create_removes_database_row_and_runtime_but_keeps_existing_base(app):
    manager = app.rag_mgr
    existing = await create(app)
    with pytest.raises(ValueError, match='not found'):
        await create(app, engine='missing/engine')
    failed = []

    async def reject(plugin, key, config):
        failed.append(key)
        raise RuntimeError('unavailable')

    app.plugin_connector.rag_on_kb_create = reject
    with pytest.raises(RuntimeError, match='unavailable'):
        await create(app)
    assert {kb['uuid'] for kb in await manager.get_all_knowledge_base_details(A)} == {existing.uuid}
    assert loaded_count(manager) == 1
    assert await manager.get_knowledge_base_by_uuid(A, failed[0]) is None
    assert await manager.get_knowledge_base_by_uuid(A, existing.uuid) is not None


async def test_directory_renders_plugin_names_and_fallbacks_without_storing_computed_fields(app):
    manager = app.rag_mgr
    engine = app.plugin_connector
    engine.engines[0]['name'] = 'Manuals'
    kb = await create(app)
    [listed] = await manager.get_all_knowledge_base_details(A)
    details = await manager.get_knowledge_base_details(A, kb.uuid)
    assert (
        listed['knowledge_engine']
        == details['knowledge_engine']
        == {
            'plugin_id': ENGINE,
            'name': {'en_US': 'Manuals', 'zh_Hans': 'Manuals'},
            'capabilities': ['doc_ingestion'],
        }
    )
    assert {'vector_operation', 'vector_index_state'}.isdisjoint(details)
    details['config_revision'] = 'saved'
    runtime = await manager.load_knowledge_base(A, details)
    assert runtime.knowledge_base_entity.config_revision == 'saved'
    with pytest.raises(WorkspaceNotFoundError):
        await manager.load_knowledge_base(B, details)
    engine.is_enable_plugin = False
    unknown = await create(app, engine='missing', initialize=False)
    fallback = await manager.get_knowledge_base_details(A, unknown.uuid)
    assert fallback['knowledge_engine'] == {
        'plugin_id': 'missing',
        'name': {'en_US': 'missing', 'zh_Hans': 'missing'},
        'capabilities': [],
    }
    await app.persistence_mgr.execute_async(
        sa.update(KnowledgeBase).where(KnowledgeBase.uuid == unknown.uuid).values(knowledge_engine_plugin_id=None)
    )
    legacy = await manager.get_knowledge_base_details(A, unknown.uuid)
    assert legacy['knowledge_engine']['name']['en_US'] == 'Internal (Legacy)'
    assert legacy['knowledge_engine']['capabilities'] == []


async def test_retrieve_separates_filters_and_keeps_per_request_overrides_local(app):
    kb = await create(app, retrieval_settings={'model': 'saved'})
    runtime = await app.rag_mgr.get_knowledge_base_by_uuid(A, kb.uuid)
    overrides = {'top_k': 2, 'filters': {'file_id': 'doc'}, 'model': 'override'}
    [first] = await runtime.retrieve(A, 'first', settings=overrides)
    [second] = await runtime.retrieve(A, 'second')
    assert first.id == 'first' and first.distance == 0.2 and first.content[0].text == 'hello'
    assert first.metadata == {'top_k': 2, 'model': 'override'}
    assert second.metadata == {'top_k': 5, 'model': 'saved'}
    assert overrides == {'top_k': 2, 'filters': {'file_id': 'doc'}, 'model': 'override'}
    context, plugin, request = app.plugin_connector.requests[0]
    assert (context, plugin) == (A, ENGINE)
    assert request['knowledge_base_id'] == request['collection_id'] == kb.uuid
    assert request['filters'] == {'file_id': 'doc'}


@pytest.mark.parametrize('mode', ['full_text', 'hybrid'])
async def test_retrieval_uses_a_peer_settings_edit_without_changing_an_admitted_query(app, mode):
    manager = app.rag_mgr
    config = {'embedding_model_uuid': 'model'} if mode == 'hybrid' else {}
    kb = await create(app, engine=LANGRAG_PLUGIN_ID, config=config, retrieval_settings={'top_k': 5})
    assert kb.retrieval_mode == mode
    admitted = await manager.get_knowledge_base_by_uuid(A, kb.uuid)
    await app.persistence_mgr.execute_async(
        sa.update(KnowledgeBase)
        .where(KnowledgeBase.uuid == kb.uuid)
        .values(config_revision='saved', retrieval_settings={'top_k': 1})
    )
    current = await manager.get_knowledge_base_by_uuid(A, kb.uuid)
    [new] = await current.retrieve(A, 'after')
    [old] = await admitted.retrieve(A, 'before')
    assert (new.metadata['top_k'], old.metadata['top_k']) == (1, 5)
    assert new.metadata['search_type'] == mode


async def test_placement_and_index_share_a_snapshot_released_before_plugin_work(app):
    db = app.persistence_mgr
    kb = await create(app, engine=LANGRAG_PLUGIN_ID)
    await db.execute_async(
        sa.update(KnowledgeBase)
        .where(KnowledgeBase.uuid == kb.uuid)
        .values(retrieval_mode='hybrid', retrieval_settings={}, vector_index_state={'epoch': 2})
    )
    sessions = []

    async def binding(workspace_uuid, *, expected_generation):
        sessions.append(db.current_session())
        return A

    app.workspace_service.get_execution_binding = binding
    current = await app.rag_mgr.get_knowledge_base_by_uuid(A, kb.uuid)
    assert sessions and all(session is not None for session in sessions)
    assert db.current_session() is None
    assert current.knowledge_base_entity.vector_index_state['epoch'] == 2
    [result] = await current.retrieve(A, 'query')
    assert result.metadata['search_type'] == 'hybrid'
    await db.execute_async(
        sa.update(KnowledgeBase).where(KnowledgeBase.uuid == kb.uuid).values(vector_index_state={'epoch': 3})
    )
    latest = await app.rag_mgr.get_knowledge_base_by_uuid(A, kb.uuid)
    assert latest.knowledge_base_entity.vector_index_state['epoch'] == 3
    assert current.knowledge_base_entity.vector_index_state['epoch'] == 2


async def test_invalid_placement_or_connector_does_not_change_the_library(app):
    manager = app.rag_mgr
    engine = app.plugin_connector
    kb = await create(app)
    runtime = await manager.get_knowledge_base_by_uuid(A, kb.uuid)
    await add_file(app, kb.uuid)
    for scope in (B, replace(A, placement_generation=1), replace(A, instance_uuid='other')):
        with pytest.raises(WorkspaceNotFoundError):
            await runtime.retrieve(scope, 'query')
    assert not engine.requests

    engine.available = False
    with pytest.raises(WorkspaceNotFoundError):
        await create(app)
    with pytest.raises(WorkspaceNotFoundError):
        await runtime._ingest_document(A, {'document_id': 'doc'}, 'upload')
    with pytest.raises(WorkspaceNotFoundError):
        await runtime.delete_file(A, 'doc')
    with pytest.raises(WorkspaceNotFoundError):
        await manager.delete_knowledge_base(A, kb.uuid)
    assert engine.created == [(ENGINE, kb.uuid, {})]
    assert not engine.deleted and not engine.removed_files and not engine.ingested
    assert await file_status(app) == 'completed'
    engine.available = True
    assert [row['uuid'] for row in await manager.get_all_knowledge_base_details(A)] == [kb.uuid]


async def test_plugin_revalidates_the_generation_before_retrieval(app):
    from langbot.pkg.plugin.connector import PluginRuntimeConnector

    kb = await create(app)
    runtime = await app.rag_mgr.get_knowledge_base_by_uuid(A, kb.uuid)

    async def moved(*args, **kwargs):
        raise WorkspaceNotFoundError('Plugin resource not found')

    # A separate connector observes a newer placement than the admitted query.
    connector_app = SimpleNamespace(
        instance_config=app.instance_config,
        workspace_service=SimpleNamespace(get_execution_binding=moved),
        logger=app.logger,
    )
    app.plugin_connector = PluginRuntimeConnector(connector_app, SimpleNamespace())
    with pytest.raises(WorkspaceNotFoundError, match='Plugin resource not found'):
        await runtime.retrieve(A, 'query')


async def test_ingestion_and_removal_keep_the_host_collection_and_parent(app):
    first = await create(app)
    second = await create(app)
    runtime = await app.rag_mgr.get_knowledge_base_by_uuid(A, first.uuid)
    other = await app.rag_mgr.get_knowledge_base_by_uuid(A, second.uuid)
    await add_file(app, first.uuid)
    engine = app.plugin_connector
    result = await runtime._ingest_document(A, {'document_id': 'doc', 'filename': 'doc.md'}, 'upload')
    assert result['status'] == 'completed'
    [(plugin, payload)] = engine.ingested
    assert plugin == ENGINE
    assert (
        payload['file_object']['metadata']['knowledge_base_id']
        == payload['knowledge_base_id']
        == payload['collection_id']
        == first.uuid
    )
    with pytest.raises(WorkspaceNotFoundError):
        await other.delete_file(A, 'doc')
    assert await file_status(app) == 'completed' and not engine.removed_files
    await runtime.delete_file(A, 'doc')
    assert engine.removed_files == [(ENGINE, 'doc', first.uuid)]
    assert await file_status(app) is None


async def test_legacy_library_without_plugin_has_no_remote_callbacks(app):
    kb = KnowledgeBase(uuid='manual', workspace_uuid=A.workspace_uuid, knowledge_engine_plugin_id=None)
    runtime = RuntimeKnowledgeBase(app, kb, A)
    assert runtime.get_knowledge_engine_plugin_id() == ''
    await runtime._on_kb_create(A)
    with pytest.raises(ValueError, match='Plugin ID required'):
        await runtime._ingest_document(A, {'document_id': 'doc'}, 'upload')
    await runtime.dispose(A)
    assert not app.plugin_connector.created and not app.plugin_connector.deleted


async def test_restart_marks_only_interrupted_files_of_an_active_workspace(app):
    manager, db = app.rag_mgr, app.persistence_mgr
    kb = await create(app)
    await add_file(app, kb.uuid, status='processing')
    active = WorkspaceExecutionBinding(A.instance_uuid, A.workspace_uuid, A.placement_generation, False, 'active')
    rows = (await db.execute_async(sa.select(KnowledgeBase))).all()
    db.mode = PersistenceMode.CLOUD_RUNTIME
    app.workspace_service.startup_data = StartupData(rows={KnowledgeBase: [(active, rows)]})
    app.workspace_service.require_active_projection = lambda: None

    async def moved(*args, **kwargs):
        raise WorkspaceNotFoundError('placement moved')

    binding = app.workspace_service.get_execution_binding
    app.workspace_service.get_execution_binding = moved
    await manager.initialize()
    assert await file_status(app) == 'processing'
    app.workspace_service.get_execution_binding = binding
    assert await manager.get_knowledge_base_by_uuid(A, kb.uuid) is None
    await manager.initialize()
    assert await file_status(app) == 'interrupted'
    assert await manager.get_knowledge_base_by_uuid(A, kb.uuid) is not None


async def test_new_placement_retires_only_its_own_cached_bases(app):
    class NoGlobalScan(dict):
        def items(self):
            raise AssertionError('generation advance scanned every knowledge runtime')

    manager = app.rag_mgr
    first = await create(app)
    second = await create(app, B)
    manager.knowledge_bases = NoGlobalScan(manager.knowledge_bases)
    current = replace(A, placement_generation=A.placement_generation + 1)
    assert await manager.get_knowledge_base_by_uuid(current, first.uuid) is None
    assert await manager.get_knowledge_base_by_uuid(B, second.uuid) is not None
    with pytest.raises(WorkspaceInvariantError, match='rolled back'):
        await manager.get_knowledge_base_by_uuid(A, first.uuid)


async def test_uncached_delete_retries_ambiguous_plugin_failure_without_recreating(app):
    manager = app.rag_mgr
    engine = app.plugin_connector
    kb = await create(app)
    await manager.remove_knowledge_base_from_runtime(A, kb.uuid)
    assert await manager.get_knowledge_base_by_uuid(A, kb.uuid) is None
    engine.delete_error = RuntimeError('unknown outcome')
    with pytest.raises(RuntimeError, match='unknown outcome'):
        await manager.delete_knowledge_base(A, kb.uuid)
    assert not app.purged
    assert await manager.get_knowledge_base_by_uuid(A, kb.uuid) is not None
    engine.delete_error = None
    await manager.delete_knowledge_base(A, kb.uuid)
    assert engine.created == [(ENGINE, kb.uuid, {})]
    assert engine.deleted == [(ENGINE, kb.uuid)] * 2
    assert await manager.get_knowledge_base_by_uuid(A, kb.uuid) is None


async def test_uninstalled_engine_retires_vectors_only_for_a_vector_backed_base(app):
    manager = app.rag_mgr
    legacy = await create(app)
    app.vector_db_mgr.enabled = False
    text = await create(app, engine=LANGRAG_PLUGIN_ID, retrieval_settings={'search_type': 'hybrid'})
    assert text.retrieval_mode == 'full_text' and text.retrieval_settings == {'search_type': 'full_text'}
    runtime = await manager.get_knowledge_base_by_uuid(A, text.uuid)
    [hit] = await runtime.retrieve(A, 'query', {'search_type': 'vector', 'top_k': 3})
    assert hit.metadata == {'search_type': 'full_text', 'top_k': 3}

    app.plugin_connector.delete_error = PluginNotInstalledError(ENGINE)
    await manager.delete_knowledge_base(A, text.uuid)
    await manager.delete_knowledge_base(A, legacy.uuid)
    assert app.purged == [(A, legacy.uuid)]


async def test_new_langrag_modes_follow_storage_availability_and_keep_explicit_preferences(app):
    config = {'embedding_model_uuid': 'model'}
    app.vector_db_mgr.enabled = False
    with pytest.raises(ValueError, match='Vector storage is disabled'):
        await create(app, engine=LANGRAG_PLUGIN_ID, config=config)
    app.persistence_mgr.knowledge_full_text_available = False
    with pytest.raises(ValueError, match='FTS5'):
        await create(app, engine=LANGRAG_PLUGIN_ID)

    app.vector_db_mgr.enabled = True
    vector = await create(app, engine=LANGRAG_PLUGIN_ID, config=config)
    assert vector.retrieval_mode == 'vector' and vector.retrieval_settings == {}
    await app.rag_mgr.delete_knowledge_base(A, vector.uuid)
    assert app.purged == [(A, vector.uuid)]

    app.persistence_mgr.knowledge_full_text_available = True
    dual = await create(app, engine=LANGRAG_PLUGIN_ID, config=config, retrieval_settings={'search_type': 'vector'})
    assert dual.retrieval_mode == 'hybrid' and dual.retrieval_settings == {'search_type': 'vector'}


async def test_plain_markdown_upload_yields_before_ingestion(app):
    kb = await create(app, engine=LANGRAG_PLUGIN_ID)
    runtime = await app.rag_mgr.get_knowledge_base_by_uuid(A, kb.uuid)
    await add_file(app, kb.uuid, status='pending', artifact_id='artifact')
    file = SimpleNamespace(uuid='doc', file_name='doc.md', extension='md', artifact_id='artifact')
    raw = b'Weekly status: operations.\n' * 50000
    heartbeat = asyncio.Event()

    async def read(*args, **kwargs):
        asyncio.get_running_loop().call_soon(heartbeat.set)
        return {'content': raw}

    async def ingest(plugin, request):
        assert heartbeat.is_set() and request['parsed_content'] is None
        return {'status': 'completed', 'document_id': request['file_object']['metadata']['document_id']}

    async def publish(*args):
        pass

    app.artifact_service = SimpleNamespace(read_business=read)
    app.plugin_connector.call_rag_ingest = ingest
    runtime.publish_markdown_index = publish
    await runtime._store_file_task(A, file, TaskContext(), file_size=len(raw), source_context=A)
    assert await file_status(app) == 'completed'


@pytest.fixture
async def images(app):
    db = app.persistence_mgr
    async with db.get_db_engine().begin() as con:
        await con.run_sync(Artifact.__table__.create)
        await con.run_sync(ArtifactReference.__table__.create)
    image_id = 'art_' + 'a' * 32
    await db.execute_async(
        sa.insert(Artifact).values(
            id=image_id,
            workspace_uuid=A.workspace_uuid,
            owner_type='user',
            owner_id='editor',
            name='image.png',
            mime_type='image/png',
            size=32,
            digest='a' * 64,
            content_ref='image',
        )
    )
    await db.execute_async(
        sa.insert(ArtifactReference).values(
            workspace_uuid=A.workspace_uuid,
            artifact_id=image_id,
            holder_type='knowledge_image',
            holder_id='doc',
        )
    )
    return app


async def test_plain_markdown_save_yields_during_image_scan():
    markdown = 'Weekly status: operations.\n' * 50000
    heartbeat = asyncio.Event()
    asyncio.get_running_loop().call_soon(heartbeat.set)
    result = await document_images.prepare_images(None, None, 'doc', markdown)
    assert heartbeat.is_set()
    assert result == (markdown, set())


@pytest.mark.parametrize('encoding', ['utf-8-sig', 'gb18030', 'utf-16', 'utf-32'])
def test_markdown_image_marker_encoding(encoding):
    markdown = '中文 ![图][id]\n[id]: Kb-ImAgE:example'
    assert document_images.markdown_with_images(markdown.encode(encoding), None) == markdown


async def test_markdown_image_marker_across_scan_boundary():
    prefix = 'x' * (65536 - 12) + '\n[id]: '
    markdown = prefix + 'DaTa:ImAgE/png;invalid\n![figure][id]'
    assert document_images.markdown_with_images(markdown.encode(), None) == markdown
    with pytest.raises(document_images.InvalidImage):
        await document_images.prepare_images(None, None, 'doc', markdown)


async def test_markdown_reference_style_image(images):
    app = images
    image_id = 'art_' + 'a' * 32
    markdown = f'![figure][id]\n\n[id]: kb-image:{image_id}'
    assert await document_images.prepare_images(app, A, 'doc', markdown) == (markdown, set())


async def test_markdown_reference_scan_heartbeat(images):
    app = images
    image_id = 'art_' + 'a' * 32
    line = 'Weekly status: operations.\n'
    markdown = f'![figure][id]\n\n[id]: kb-image:{image_id}\n' + line * (4 * 1024 * 1024 // len(line))
    loop = asyncio.get_running_loop()
    ticks = []
    done = asyncio.Event()

    async def heartbeat():
        ticks.append(loop.time())
        while not done.is_set():
            await asyncio.sleep(0.005)
            ticks.append(loop.time())

    task = asyncio.create_task(heartbeat())
    await asyncio.sleep(0)
    try:
        result = await document_images.prepare_images(app, A, 'doc', markdown)
    finally:
        done.set()
        await task  # Include the first tick after prepare_images returns.

    assert result == (markdown, set())
    assert max(b - a for a, b in zip(ticks, ticks[1:])) < 0.040


async def test_image_scan_matches_whole_document_regexes():
    step = 64 * 1024
    reference = 'kb-image:art_' + 'a' * 32
    data = 'DaTa:ImAgE/png;base64,' + 'A' * (2 * step)
    destination = '![figure](<' + 'a' * (2 * step) + ' file.png>)'
    rng = random.Random(3815)
    fragments = [
        'ordinary text\n',
        reference,
        reference.upper(),
        'Kb-image:art_' + 'a' * 32,
        'data:image/broken',
        'DATA:İMAGE/png;base64,YQ==',
        '![broken',
        '![ok](figure.png "title")',
        r'![a\]b](<a b.png>)',
        '![nested](![image](path))',
    ]
    documents = [
        'x' * (step - offset) + token + '\n' + reference
        for token in (reference, data, destination)
        for offset in (1, 5, 32)
    ]
    documents.append('x' * (step - len(reference)) + reference + 'z')
    documents.append(' '.join(rng.choices(fragments, k=10000)))

    for markdown in documents:
        for prefix, pattern in [
            ('![', document_images._DESTINATION),
            ('data:image/', document_images._DATA),
            ('kb-image:', document_images._REFERENCE),
        ]:
            expected = [match.regs for match in pattern.finditer(markdown)]
            actual = [match.regs async for match in document_images._scan_images(markdown, prefix, pattern)]
            assert actual == expected
        marker = re.compile(r'data:image/', re.I)
        assert document_images._has_marker(markdown, marker) == bool(marker.search(markdown))


async def test_image_replacements_across_scan_boundaries(monkeypatch, images):
    step = 64 * 1024
    path = 'a' * (2 * step) + ' file.png'
    link = f'![figure](<{path}> "title")'
    data = 'DaTa:ImAgE/png;base64,' + 'A' * (2 * step)
    markdown = 'x' * (step - 1) + link + '\n'
    markdown += 'x' * (step - len(markdown) % step - 3) + data + '\n' + link
    archive = ('doc.md', {path: b'archive'})
    ids = ['art_' + letter * 32 for letter in 'bc']
    saved = []

    async def create(_app, context, content):
        saved.append(content)
        return {'id': ids[len(saved) - 1]}

    monkeypatch.setattr(document_images, 'create_image', create)

    expected = document_images._DESTINATION.sub(lambda m: m[0].replace(m['angle'], 'kb-image:' + ids[0]), markdown)
    expected = document_images._DATA.sub('kb-image:' + ids[1], expected)
    result = await document_images.prepare_images(images, A, 'doc', markdown, archive=archive)
    assert result == (expected, set(document_images._REFERENCE.findall(expected)))
    assert saved == [b'archive', bytes(2 * step * 3 // 4)]


async def test_invalid_data_after_replacement_across_scan_boundary(monkeypatch, images):
    image_id = 'art_' + 'b' * 32

    async def create(_app, context, content):
        return {'id': image_id}

    monkeypatch.setattr(document_images, 'create_image', create)
    padding = ' ' * (65536 - len('kb-image:' + image_id) - 4)
    markdown = 'data:image/png;base64,YQ==' + padding + 'DaTa:ImAgE/broken'
    with pytest.raises(document_images.InvalidImage, match='Use a valid Base64'):
        await document_images.prepare_images(images, A, 'doc', markdown)
