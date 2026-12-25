"""Milvus stores text for legacy collections and only identities for dual indexes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.rag.service.runtime import RAGRuntimeService
from langbot.pkg.vector.mgr import VectorDBManager
from langbot.pkg.vector.vdbs.milvus import MilvusVectorDatabase


def _adapter():
    adapter = MilvusVectorDatabase.__new__(MilvusVectorDatabase)
    adapter.ap = SimpleNamespace(logger=Mock(), persistence_mgr=Mock())
    adapter.client = Mock()
    adapter._collections = {'library'}
    return adapter


@pytest.mark.asyncio
async def test_dual_index_hydrates_milvus_hit_by_logical_chunk_id():
    adapter = _adapter()
    app = adapter.ap
    app.vector_db_mgr = VectorDBManager(app)
    app.vector_db_mgr.vector_db = adapter
    app.vector_db_mgr._resolve_physical_collection_name = AsyncMock(return_value='library')
    service = RAGRuntimeService(app)
    service._resolve_knowledge_base = AsyncMock(return_value=('kb', 'hybrid'))
    context = ExecutionContext('instance', 'workspace', 1)
    vector = [1.0, 0.0]
    await service.upsert_chunk_vectors(context, 'kb', [vector], ['chunk-a'], ['edit:upload:file-a'])
    (row,) = adapter.client.insert.call_args.kwargs['data']
    assert row['id'] != 'chunk-a'
    assert row['text'] == ''
    assert row['chunk_uuid'] == 'chunk-a'
    assert row['file_id'] == 'edit:upload:file-a'

    adapter.client.search.return_value = [[{'id': row['id'], 'distance': 0.25, 'entity': row}]]
    metadata = {'text': 'Source passage', 'file_id': 'file-a'}
    service.text_store.get_by_ids = AsyncMock(return_value={'chunk-a': {'metadata': metadata}})
    hits = await service.vector_search(context, 'kb', vector, 1)
    assert 'chunk_uuid' in adapter.client.search.call_args.kwargs['output_fields']
    service.text_store.get_by_ids.assert_awaited_once_with(context, 'kb', ['chunk-a'], None)
    assert hits == [{'id': 'chunk-a', 'distance': 0.25, 'metadata': metadata}]


@pytest.mark.asyncio
async def test_legacy_milvus_insert_keeps_passage_text():
    adapter = _adapter()
    metadata = {'text': 'Original passage', 'uuid': 'chunk-b', 'file_id': 'file-b'}
    await adapter.add_embeddings('library', ['vector-b'], [[0.0, 1.0]], [metadata])
    (row,) = adapter.client.insert.call_args.kwargs['data']
    assert row['text'] == 'Original passage'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'file_id, expected',
    [
        ('file-a', 'file_id == "file-a"'),
        ('x" or file_id != "', 'file_id == "x\\" or file_id != \\""'),
        ('back\\slash', 'file_id == "back\\\\slash"'),
    ],
)
async def test_delete_by_file_id_quotes_the_file_id(file_id, expected):
    adapter = _adapter()
    await adapter.delete_by_file_id('library', file_id)
    assert adapter.client.delete.call_args.kwargs == {'collection_name': 'library', 'filter': expected}
