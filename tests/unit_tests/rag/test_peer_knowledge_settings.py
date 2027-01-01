"""A warm reader must see the next saved revision without changing an in-flight search."""

import pytest

from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from tests.utils.knowledge_service import CONTEXT, ENGINE, knowledge_service


@pytest.fixture
async def peers():
    async with knowledge_service() as writer, knowledge_service() as reader:
        # Independent managers and plugin clients against one database.
        reader.ap.persistence_mgr.db = writer.ap.persistence_mgr.db
        yield writer, reader


@pytest.mark.parametrize('plugin', [ENGINE, LANGRAG_PLUGIN_ID], ids=['legacy', 'vector'])
async def test_warm_reader_sees_saved_retrieval_limit_and_deletion(peers, plugin):
    writer, reader = peers
    writer.ap.persistence_mgr.knowledge_full_text_available = False
    reader.ap.persistence_mgr.knowledge_full_text_available = False
    key = await writer.create_knowledge_base(
        CONTEXT,
        {
            'knowledge_engine_plugin_id': plugin,
            'creation_settings': {'embedding_model_uuid': 'model'},
            'retrieval_settings': {'top_k': 7},
        },
    )
    saved = await reader.get_knowledge_base(CONTEXT, key)
    assert saved['retrieval_mode'] == ('vector' if plugin == LANGRAG_PLUGIN_ID else 'legacy')
    admitted = await reader.ap.rag_mgr.load_knowledge_base(CONTEXT, saved)
    requests = []

    async def retrieve(plugin_id, request, *, context):
        assert reader.ap.persistence_mgr.current_session() is None
        limit = request['retrieval_settings']['top_k']
        requests.append((request['query'], limit))
        return {'results': []}

    async def remove(*args):
        pass

    reader.ap.plugin_connector.call_rag_retrieve = retrieve
    writer.ap.plugin_connector.rag_on_kb_delete = remove
    writer.ap.vector_db_mgr.delete_collection = remove
    await writer.update_knowledge_base(
        CONTEXT, key, {'retrieval_settings': {'top_k': 1}}, expected_revision=saved['config_revision']
    )
    await reader.retrieve_knowledge_base(CONTEXT, key, 'new')
    await admitted.retrieve(CONTEXT, 'in progress')
    assert requests == [('new', 1), ('in progress', 7)]
    await writer.delete_knowledge_base(CONTEXT, key)
    with pytest.raises(WorkspaceNotFoundError):
        await reader.retrieve_knowledge_base(CONTEXT, key, 'deleted')
    assert len(requests) == 2


async def test_warm_reader_cannot_search_a_base_restored_to_draft(peers):
    writer, reader = peers
    key = await writer.create_knowledge_base(
        CONTEXT, {'knowledge_engine_plugin_id': ENGINE, 'defer_initialization': True}
    )

    async def fail_after_load(*_args):
        # A second Core started while the first was waiting for the engine.
        provisional = await reader.get_knowledge_base(CONTEXT, key)
        assert provisional['initialized'] is True
        await reader.ap.rag_mgr.load_knowledge_base(CONTEXT, provisional)
        raise RuntimeError('engine offline')

    writer.ap.plugin_connector.rag_on_kb_create = fail_after_load
    with pytest.raises(RuntimeError, match='engine offline'):
        await writer.update_knowledge_base(CONTEXT, key, {'initialize_engine': True})
    assert (await reader.get_knowledge_base(CONTEXT, key))['initialized'] is False
    assert await reader.ap.rag_mgr.get_knowledge_base_by_uuid(CONTEXT, key) is None
