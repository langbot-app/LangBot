from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from langbot.pkg.vector.vdbs.seekdb import SeekDBVectorDatabase


def _adapter_with_collection(collection: MagicMock) -> SeekDBVectorDatabase:
    adapter = SeekDBVectorDatabase.__new__(SeekDBVectorDatabase)
    adapter.ap = SimpleNamespace(logger=MagicMock())
    adapter.client = MagicMock()
    adapter.client.has_collection.return_value = True
    adapter._collections = {'knowledge_base': collection}
    adapter._runtime_cache_limit = 16
    return adapter


@pytest.mark.asyncio
async def test_add_embeddings_upserts_and_preserves_text() -> None:
    collection = MagicMock()
    adapter = _adapter_with_collection(collection)
    adapter._get_or_create_collection_internal = AsyncMock(return_value=collection)
    original = 'He said "hello".\nC:\\notes\\file.txt isn\'t empty. 中文'

    await adapter.add_embeddings(
        collection='knowledge_base',
        ids=['document-a'],
        embeddings_list=[[1.0, 0.0, 0.0]],
        metadatas=[{'text': original}],
        documents=[original],
    )

    collection.upsert.assert_called_once_with(
        ids=['document-a'],
        embeddings=[[1.0, 0.0, 0.0]],
        metadatas=[{'text': original}],
        documents=[original],
    )
    collection.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('search_type', 'scores', 'expected_distances'),
    [
        ('full_text', [0.4508196721, 0.25], [0.5491803279, 0.75]),
        ('hybrid', [0.0328, 0.0323, 0.0159], [0.9672, 0.9677, 0.9841]),
    ],
)
async def test_search_converts_relevance_scores_to_distances(
    search_type: str,
    scores: list[float],
    expected_distances: list[float],
) -> None:
    collection = MagicMock()
    collection.hybrid_search.return_value = {
        'ids': [['best', 'weak', 'noise'][: len(scores)]],
        'metadatas': [[{} for _ in scores]],
        'distances': [scores],
    }
    adapter = _adapter_with_collection(collection)

    results = await adapter.search(
        collection='knowledge_base',
        query_embedding=[1.0, 0.0, 0.0],
        k=len(scores),
        search_type=search_type,
        query_text='orchid',
        vector_weight=0.65,
    )

    assert results['distances'][0] == pytest.approx(expected_distances)
    assert results['distances'][0] == sorted(results['distances'][0])


@pytest.mark.asyncio
async def test_vector_search_keeps_seekdb_cosine_distances() -> None:
    collection = MagicMock()
    collection.query.return_value = {
        'ids': [['best', 'weak']],
        'metadatas': [[{}, {}]],
        'distances': [[0.1, 0.25]],
    }
    adapter = _adapter_with_collection(collection)

    results = await adapter.search(
        collection='knowledge_base',
        query_embedding=[1.0, 0.0, 0.0],
        k=2,
        search_type='vector',
    )

    assert results['distances'] == [[0.1, 0.25]]


@pytest.mark.asyncio
async def test_full_text_and_hybrid_sanitize_percent_signs_for_pyseekdb() -> None:
    collection = MagicMock()
    collection.hybrid_search.return_value = {
        'ids': [['d1']],
        'metadatas': [[{}]],
        'distances': [[0.5]],
    }
    collection.query.return_value = {
        'ids': [['d1']],
        'metadatas': [[{}]],
        'distances': [[0.2]],
    }
    adapter = _adapter_with_collection(collection)

    await adapter.search(
        collection='knowledge_base',
        query_embedding=[1.0, 0.0, 0.0],
        k=3,
        search_type='full_text',
        query_text='5% of adults and 10% in women',
    )
    ft_call = collection.hybrid_search.call_args.kwargs
    assert '%' not in ft_call['query']['where_document']['$contains']
    assert ft_call['query']['where_document']['$contains'] == '5 adults 10 women'

    await adapter.search(
        collection='knowledge_base',
        query_embedding=[1.0, 0.0, 0.0],
        k=3,
        search_type='hybrid',
        query_text='50%s improvement',
        vector_weight=0.7,
    )
    hyb_call = collection.hybrid_search.call_args.kwargs
    assert '%' not in hyb_call['query']['where_document']['$contains']
    assert hyb_call['query']['where_document']['$contains'] == '50 improvement'
    assert hyb_call['query']['n_results'] == 20
    assert hyb_call['knn']['n_results'] == 20
    assert hyb_call['rank']['rrf']['rank_constant'] == 60
    assert hyb_call['rank']['rrf']['weights'] == pytest.approx([0.3, 0.7])

    # Percent-only query degrades cleanly without passing '%' to pyseekdb
    empty_ft = await adapter.search(
        collection='knowledge_base',
        query_embedding=[1.0, 0.0, 0.0],
        k=3,
        search_type='full_text',
        query_text='%%%',
    )
    assert empty_ft == {'ids': [[]], 'metadatas': [[]], 'distances': [[]]}

    fallback_hyb = await adapter.search(
        collection='knowledge_base',
        query_embedding=[1.0, 0.0, 0.0],
        k=3,
        search_type='hybrid',
        query_text='%%%',
    )
    assert fallback_hyb['ids'] == [['d1']]
    collection.query.assert_called_once()


@pytest.mark.asyncio
async def test_hybrid_search_falls_back_when_server_rejects_weighted_rrf() -> None:
    collection = MagicMock()
    collection.hybrid_search.side_effect = [
        ValueError('Weighted RRF (rank.rrf.weights) requires SeekDB >= 1.1.0.'),
        {'ids': [['d1']], 'metadatas': [[{}]], 'distances': [[0.03]]},
    ]
    adapter = _adapter_with_collection(collection)

    results = await adapter.search(
        collection='knowledge_base',
        query_embedding=[1.0, 0.0, 0.0],
        k=5,
        search_type='hybrid',
        query_text='orchid flower',
        vector_weight=0.7,
    )

    assert results['ids'] == [['d1']]
    assert collection.hybrid_search.call_count == 2
    first_rank = collection.hybrid_search.call_args_list[0].kwargs['rank']
    second_rank = collection.hybrid_search.call_args_list[1].kwargs['rank']
    assert 'weights' in first_rank['rrf']
    assert second_rank == {'rrf': {'rank_constant': 60}}
