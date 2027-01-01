"""Knowledge service contracts across persistence, runtime and the plugin boundary."""

import asyncio
from dataclasses import replace

import pytest

from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.service.config_revision import ConfigConflict
from langbot.pkg.core.taskmgr import AsyncTaskManager
from langbot.pkg.rag.errors import KnowledgeUploadUnavailable
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from langbot.pkg.storage.mgr import StorageMgr
from langbot.pkg.storage.providers import localstorage
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from tests.utils.knowledge_service import CONTEXT as A, ENGINE, knowledge_service

pytestmark = pytest.mark.asyncio
B = replace(A, workspace_uuid='00000000-0000-0000-0000-00000000000b')


@pytest.fixture
async def service():
    async with knowledge_service() as instance:
        yield instance


async def create(service, context=A, plugin=ENGINE, **fields):
    return await service.create_knowledge_base(context, {'knowledge_engine_plugin_id': plugin, **fields})


async def test_directory_and_quota_only_include_this_workspace(service):
    service.ap.instance_config.data = {'system': {'limitation': {'max_knowledge_bases': 1}}}
    other = await create(service, B)
    assert await service.get_knowledge_bases(A) == []
    assert await service.get_knowledge_base(A, other) is None
    key = await create(service, description='Support')
    with pytest.raises(ValueError, match='Maximum number'):
        await create(service)
    assert [row['uuid'] for row in await service.get_knowledge_bases(A)] == [key]
    service.ap.plugin_connector.available = False
    assert await service.get_knowledge_base_summaries(A) == [
        {
            'uuid': key,
            'name': 'Untitled',
            'description': 'Support',
            'knowledge_engine_plugin_id': ENGINE,
            'initialized': True,
        }
    ]


async def test_foreign_parent_cannot_be_read_changed_or_deleted(service):
    other = await create(service, B, name='Other')
    with pytest.raises(WorkspaceNotFoundError):
        await service.update_knowledge_base(A, other, {'name': 'Stolen'})
    with pytest.raises(WorkspaceNotFoundError):
        await service.retrieve_knowledge_base(A, other, 'query')
    with pytest.raises(WorkspaceNotFoundError):
        await service.get_files_by_knowledge_base(A, other)
    with pytest.raises(WorkspaceNotFoundError):
        await service.delete_knowledge_base(A, other)
    assert (await service.get_knowledge_base(B, other))['name'] == 'Other'


async def test_edit_preserves_identity_and_does_not_change_other_bases(service):
    key = await create(service, name='Before')
    sibling = await create(service, name='Sibling')
    before = await service.get_knowledge_base(A, key)
    await service.update_knowledge_base(A, key, {'uuid': 'ignored', 'workspace_uuid': B.workspace_uuid})
    assert await service.get_knowledge_base(A, key) == before
    revision = await service.update_knowledge_base(
        A, key, {'uuid': 'ignored', 'name': 'New', 'description': 'Fresh'}, expected_revision=before['config_revision']
    )
    saved = await service.get_knowledge_base(A, key)
    assert (saved['name'], saved['description'], saved['config_revision']) == ('New', 'Fresh', revision)
    assert revision != before['config_revision']
    assert (await service.get_knowledge_base(A, sibling))['name'] == 'Sibling'


async def test_viewer_projections_do_not_mutate_stored_settings(service):
    settings = {'dify_apikey': 'test-value', 'headers': {'Authorization': 'test-header'}}
    with pytest.raises(ValueError, match='no existing value'):
        await create(service, creation_settings={'dify_apikey': '***'})
    key = await create(service, creation_settings=settings)
    (listed,) = await service.get_knowledge_bases(A)
    for view in [listed, await service.get_knowledge_base(A, key)]:
        assert view['creation_settings'] == {'dify_apikey': '***', 'headers': {'Authorization': '***'}}
    assert (await service.get_knowledge_base(A, key, include_secret=True))['creation_settings'] == settings
    assert (await service.get_knowledge_bases(A, include_secret=True))[0]['creation_settings'] == settings


async def test_draft_defers_validation_until_initialization(service):
    plugin = service.ap.plugin_connector
    plugin.creation_schema = {'schema': [{'name': 'endpoint', 'label': {'en_US': 'Endpoint'}, 'required': True}]}
    with pytest.raises(ValueError, match='knowledge_engine_plugin_id is required'):
        await service.create_knowledge_base(A, {})
    with pytest.raises(ValueError, match='Endpoint is required'):
        await create(service)
    draft = await create(service, defer_initialization=True)
    assert not plugin.created
    assert not (await service.get_knowledge_base(A, draft))['initialized']
    with pytest.raises(WorkspaceNotFoundError):
        await service.retrieve_knowledge_base(A, draft, 'query')
    settings = {'endpoint': 'https://example.invalid'}
    await service.update_knowledge_base(A, draft, {'initialize_engine': True, 'creation_settings': settings})
    ready = await service.get_knowledge_base(A, draft)
    assert ready['initialized'] and ready['creation_settings'] == settings
    assert plugin.created == [(ENGINE, draft, settings)]


@pytest.mark.parametrize('initialize', [False, True])
async def test_edit_during_validation_keeps_the_winning_draft_or_engine(service, initialize):
    key = await create(service, defer_initialization=True)
    original = await service.get_knowledge_base(A, key)
    plugin = service.ap.plugin_connector

    async def edit_elsewhere(plugin_id):
        del plugin.get_rag_creation_schema
        await service.update_knowledge_base(A, key, {'name': 'Winner', 'initialize_engine': initialize})
        return {}

    plugin.get_rag_creation_schema = edit_elsewhere
    with pytest.raises(ConfigConflict):
        await service.update_knowledge_base(
            A, key, {'name': 'Stale', 'initialize_engine': True}, expected_revision=original['config_revision']
        )
    assert (await service.get_knowledge_base(A, key))['name'] == 'Winner'
    runtime = await service.ap.rag_mgr.get_knowledge_base_by_uuid(A, key)
    if initialize:
        assert plugin.created == [(ENGINE, key, {})]
        assert runtime is not None and runtime.get_name() == 'Winner'
    else:
        assert not plugin.created and runtime is None


@pytest.mark.parametrize('response', [TimeoutError(), {'schema': []}, [{'name': 'embedding_model_uuid'}]])
async def test_text_only_requires_explicit_support_but_vector_creation_does_not(service, response):
    async def schema(plugin_id):
        if isinstance(response, Exception):
            raise response
        return response

    service.ap.plugin_connector.get_rag_creation_schema = schema
    with pytest.raises(ValueError, match='text-only support'):
        await create(service, plugin=LANGRAG_PLUGIN_ID)
    key = await create(service, plugin=LANGRAG_PLUGIN_ID, creation_settings={'embedding_model_uuid': 'model'})
    (saved,) = await service.get_knowledge_bases(A)
    assert saved['uuid'] == key and saved['creation_settings']['embedding_model_uuid'] == 'model'


async def test_failed_text_initialization_restores_the_draft_and_retry_uses_full_text(service):
    plugin = service.ap.plugin_connector
    draft = await create(
        service, plugin=LANGRAG_PLUGIN_ID, defer_initialization=True, retrieval_settings={'search_type': 'vector'}
    )
    plugin.creation_schema = [{'name': 'embedding_model_uuid', 'required': True}]
    edit = {'initialize_engine': True, 'retrieval_settings': {'search_type': 'hybrid'}}
    with pytest.raises(ValueError, match='required'):
        await service.update_knowledge_base(A, draft, edit)

    async def reject(plugin_id, kb_id, config):
        raise RuntimeError('engine unavailable')

    plugin.creation_schema[0]['required'] = False
    plugin.rag_on_kb_create = reject
    with pytest.raises(RuntimeError, match='engine unavailable'):
        await service.update_knowledge_base(A, draft, edit)
    saved = await service.get_knowledge_base(A, draft)
    assert not saved['initialized'] and saved['retrieval_mode'] == 'legacy'
    assert saved['retrieval_settings'] == {'search_type': 'vector'}
    del plugin.rag_on_kb_create
    await service.update_knowledge_base(A, draft, edit)
    ready = await service.get_knowledge_base(A, draft)
    assert ready['initialized'] and ready['retrieval_mode'] == 'full_text'
    assert ready['retrieval_settings']['search_type'] == 'full_text'


async def test_retrieval_combines_saved_and_per_query_settings_without_changing_the_base(service):
    async def retrieve(plugin_id, request, *, context):
        assert context == A and plugin_id == ENGINE and request['knowledge_base_id'] == key
        result = {'id': request['query'], 'content': [], 'metadata': request['retrieval_settings'], 'distance': 0.2}
        return {'results': [result]}

    key = await create(service, retrieval_settings={'top_k': 7, 'lang': 'en'})
    service.ap.plugin_connector.call_rag_retrieve = retrieve
    (hit,) = await service.retrieve_knowledge_base(A, key, 'query', {'top_k': 3})
    assert hit['id'] == 'query' and hit['metadata'] == {'top_k': 3, 'lang': 'en'}
    (saved,) = await service.retrieve_knowledge_base(A, key, 'next')
    assert saved['metadata'] == {'top_k': 7, 'lang': 'en'}


async def test_file_lifecycle_uses_the_parent_capabilities_and_engine_document_id(service, monkeypatch, tmp_path):
    app = service.ap
    plugin = app.plugin_connector
    kb = await create(service)
    other = await create(service)
    deleted = []

    async def ingest(plugin_id, request):
        assert plugin_id == ENGINE and request['knowledge_base_id'] == kb
        return {'document_id': 'remote-id', 'status': 'completed'}

    async def remove(plugin_id, document_id, kb_id):
        deleted.append((plugin_id, document_id, kb_id))
        return True

    plugin.call_rag_ingest = ingest
    plugin.call_rag_delete_document = remove
    app.event_loop = asyncio.get_running_loop()
    app.task_mgr = AsyncTaskManager(app)
    monkeypatch.setattr(localstorage, 'LOCAL_STORAGE_PATH', str(tmp_path))
    app.storage_mgr = StorageMgr(app)
    app.storage_mgr.storage_provider = localstorage.LocalStorageProvider(app)
    upload = await app.storage_mgr.save_scoped(
        A, owner_type='upload_document', owner='editor', key='a.txt', value=b'FAQ'
    )
    try:
        plugin.engines[0]['capabilities'] = []
        with pytest.raises(KnowledgeUploadUnavailable, match='installed and enabled'):
            await service.store_file(A, kb, upload)
        assert await service.get_files_by_knowledge_base(A, kb) == []
        plugin.engines[0]['capabilities'] = ['doc_ingestion']
        task = await service.store_file(A, kb, upload)
        assert isinstance(task, int)
    finally:
        await app.task_mgr.wait_all()
    (file,) = await service.get_files_by_knowledge_base(A, kb)
    assert file['status'] == 'completed'
    assert await service.get_files_by_knowledge_base(A, other) == []

    plugin.engines[0]['capabilities'] = []
    with pytest.raises(Exception, match='does not support document deletion'):
        await service.delete_file(A, kb, file['uuid'])
    assert not deleted
    plugin.engines[0]['capabilities'] = ['doc_ingestion']
    await service.delete_file(A, kb, file['uuid'])
    assert deleted == [(ENGINE, 'remote-id', kb)]
    assert await service.get_files_by_knowledge_base(A, kb) == []


async def test_missing_workspace_cannot_reach_an_engine(service):
    with pytest.raises(WorkspaceRequiredError):
        await service.get_knowledge_bases(None)
    with pytest.raises(WorkspaceRequiredError):
        await create(service, None)
    with pytest.raises(WorkspaceRequiredError):
        await service.list_knowledge_engines(None)
    with pytest.raises(WorkspaceRequiredError):
        await service.get_engine_creation_schema(None, ENGINE)
    assert not service.ap.plugin_connector.created


async def test_schema_lookup_distinguishes_disabled_missing_and_unavailable_engines(service):
    plugin = service.ap.plugin_connector
    plugin.is_enable_plugin = False
    assert await service.list_knowledge_engines(A) == []
    plugin.is_enable_plugin = True
    assert await service.list_knowledge_engines(A) == plugin.engines
    with pytest.raises(WorkspaceNotFoundError, match='Knowledge engine not found'):
        await service.get_engine_creation_schema(A, 'missing/engine')
    plugin.creation_schema = {'schema': ['creation']}
    plugin.retrieval_schema = {'schema': ['retrieval']}
    assert await service.get_engine_creation_schema(A, ENGINE) == plugin.creation_schema
    assert await service.get_engine_retrieval_schema(A, ENGINE) == plugin.retrieval_schema

    async def offline(*args):
        raise RuntimeError('offline')

    plugin.get_rag_creation_schema = plugin.get_rag_retrieval_schema = offline
    with pytest.raises(RuntimeError, match='offline'):
        await service.get_engine_creation_schema(A, ENGINE)
    with pytest.raises(RuntimeError, match='offline'):
        await service.get_engine_retrieval_schema(A, ENGINE)
    plugin.list_knowledge_engines = offline
    with pytest.raises(RuntimeError, match='offline'):
        await service.list_knowledge_engines(A)
    plugin.available = False
    with pytest.raises(WorkspaceNotFoundError, match='Plugin resource not found'):
        await service.list_knowledge_engines(A)


async def test_placement_change_during_schema_validation_stops_further_dispatch(service):
    plugin = service.ap.plugin_connector
    retrievals = []

    async def moved(plugin_id):
        plugin.available = False
        return {}

    async def retrieval(plugin_id):
        retrievals.append(plugin_id)
        return {}

    plugin.get_rag_creation_schema = moved
    plugin.get_rag_retrieval_schema = retrieval
    with pytest.raises(WorkspaceNotFoundError, match='Plugin resource not found'):
        await create(service)
    assert not retrievals and not plugin.created
    assert await service.get_knowledge_base_summaries(A) == []
