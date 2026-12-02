"""Real embedded SeekDB regression tests.

Install the optional dependency before running these slow tests::

    uv sync --dev --extra seekdb
    uv run pytest tests/integration/vector/test_seekdb.py -m slow -q
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
import uuid

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.seekdb]


@pytest.fixture
async def backend(tmp_path):
    pytest.importorskip('pyseekdb')
    from langbot.pkg.vector.vdbs.seekdb import SeekDBVectorDatabase

    app = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'vdb': {
                    'runtime_cache_limit': 16,
                    'seekdb': {
                        'mode': 'embedded',
                        'path': str(tmp_path),
                        'database': 'langbot_test',
                    },
                }
            }
        ),
        logger=SimpleNamespace(
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
        ),
    )
    database = SeekDBVectorDatabase(app)
    collection = f'test_{uuid.uuid4().hex}'
    yield database, collection

    await database.delete_collection(collection)
    await database.close()


@pytest.mark.asyncio
@pytest.mark.contract('vector_round_trip')
async def test_upsert_and_text_round_trip(backend) -> None:
    database, collection = backend
    original = 'He said "hello".\nC:\\notes\\file.txt isn\'t empty. 中文'
    updated = f'Updated: {original}'

    await database.add_embeddings(
        collection,
        ['document-a'],
        [[1.0, 0.0, 0.0]],
        [{'file_id': 'file-a', 'text': original}],
        [original],
    )
    await database.add_embeddings(
        collection,
        ['document-a'],
        [[0.0, 1.0, 0.0]],
        [{'file_id': 'file-a', 'text': updated}],
        [updated],
    )

    items, _ = await database.list_by_filter(collection, {'file_id': 'file-a'})

    assert len(items) == 1
    assert items[0]['id'] == 'document-a'
    assert items[0]['document'] == updated
    assert items[0]['metadata']['text'] == updated


@pytest.mark.asyncio
@pytest.mark.contract('hybrid_relevance')
async def test_full_text_and_hybrid_results_keep_relevance_order(backend) -> None:
    database, collection = backend
    documents = [
        'orchid orchid orchid flower',
        'orchid grows in a garden with many other beautiful plants',
        'a completely unrelated topic',
    ]

    await database.add_embeddings(
        collection,
        ['best', 'weak', 'noise'],
        [[1.0, 0.0, 0.0], [0.9, 0.1, 0.0], [0.0, 0.0, 1.0]],
        [
            {'file_id': item_id, 'document_id': item_id, 'text': document}
            for item_id, document in zip(['best', 'weak', 'noise'], documents, strict=True)
        ],
        documents,
    )
    seekdb_collection = await database.get_or_create_collection(collection)
    await asyncio.to_thread(seekdb_collection.refresh_index)

    full_text = await database.search(
        collection,
        [1.0, 0.0, 0.0],
        k=3,
        search_type='full_text',
        query_text='orchid',
    )
    hybrid = await database.search(
        collection,
        [1.0, 0.0, 0.0],
        k=3,
        search_type='hybrid',
        query_text='orchid',
        vector_weight=0.65,
    )

    assert full_text['ids'][0][:2] == ['best', 'weak']
    assert full_text['distances'][0] == sorted(full_text['distances'][0])
    assert hybrid['ids'][0] == ['best', 'weak', 'noise']
    assert hybrid['distances'][0] == sorted(hybrid['distances'][0])


@pytest.mark.asyncio
@pytest.mark.contract('hybrid_relevance')
async def test_full_text_and_hybrid_handle_single_quotes_without_sql_error(backend) -> None:
    database, collection = backend
    documents = [
        "Patients with Crohn's Disease show altered gut microbiota.",
        "The 'charge zipper mechanism' controls protein translocation.",
        'An unrelated document about astronomy.',
    ]

    await database.add_embeddings(
        collection,
        ['crohn', 'zipper', 'astro'],
        [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
        [
            {'file_id': item_id, 'document_id': item_id, 'text': document}
            for item_id, document in zip(['crohn', 'zipper', 'astro'], documents, strict=True)
        ],
        documents,
    )
    seekdb_collection = await database.get_or_create_collection(collection)
    await asyncio.to_thread(seekdb_collection.refresh_index)

    for query_text, expected_top in (
        ("Crohn's Disease.", 'crohn'),
        ("The 'charge zipper mechanism' controls translocation.", 'zipper'),
    ):
        full_text = await database.search(
            collection,
            [1.0, 0.0, 0.0],
            k=3,
            search_type='full_text',
            query_text=query_text,
        )
        hybrid = await database.search(
            collection,
            [0.0, 0.0, 1.0],
            k=3,
            search_type='hybrid',
            query_text=query_text,
            vector_weight=0.5,
        )
        assert expected_top in full_text['ids'][0]
        assert expected_top in hybrid['ids'][0]


@pytest.mark.asyncio
@pytest.mark.contract('hybrid_relevance')
async def test_full_text_and_hybrid_handle_percent_signs_without_format_error(backend) -> None:
    database, collection = backend
    documents = [
        '7-day-old adult Caenorhabditis elegans exhibit approximately 5% of the learning capacity seen in 1-day old adults.',
        'Incidence of heart failure decreased by 10% in women since 1979.',
        'An unrelated document about astronomy.',
    ]

    await database.add_embeddings(
        collection,
        ['elegans', 'heart', 'astro'],
        [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
        [
            {'file_id': item_id, 'document_id': item_id, 'text': document}
            for item_id, document in zip(['elegans', 'heart', 'astro'], documents, strict=True)
        ],
        documents,
    )
    seekdb_collection = await database.get_or_create_collection(collection)
    await asyncio.to_thread(seekdb_collection.refresh_index)

    for query_text, expected_top in (
        ('Caenorhabditis elegans exhibit 5% of the learning capacity.', 'elegans'),
        ('Heart failure decreased by 10% in women.', 'heart'),
    ):
        full_text = await database.search(
            collection,
            [1.0, 0.0, 0.0],
            k=3,
            search_type='full_text',
            query_text=query_text,
        )
        hybrid = await database.search(
            collection,
            [0.0, 0.0, 1.0],
            k=3,
            search_type='hybrid',
            query_text=query_text,
            vector_weight=0.5,
        )
        assert expected_top in full_text['ids'][0]
        assert expected_top in hybrid['ids'][0]


@pytest.mark.asyncio
@pytest.mark.contract('hybrid_relevance')
async def test_hybrid_weighted_rrf_honors_vector_weight(backend) -> None:
    database, collection = backend
    documents = [
        'General discussion about cloud latency and telemetry.',
        'Overview of distributed storage benchmarks.',
        'Summary of network throughput measurements.',
        'Exact incident ticket AUTH-4017 resolved on Tuesday.',
    ]

    await database.add_embeddings(
        collection,
        ['vec_hit', 'filler_1', 'filler_2', 'lex_hit'],
        [[1.0, 0.0, 0.0], [0.95, 0.05, 0.0], [0.9, 0.1, 0.0], [0.0, 1.0, 0.0]],
        [{'file_id': f'f{i}', 'text': doc} for i, doc in enumerate(documents, start=1)],
        documents,
    )
    seekdb_collection = await database.get_or_create_collection(collection)
    await asyncio.to_thread(seekdb_collection.refresh_index)

    lexical_heavy = await database.search(
        collection,
        [1.0, 0.0, 0.0],
        k=3,
        search_type='hybrid',
        query_text='AUTH-4017',
        vector_weight=0.1,
    )
    vector_heavy = await database.search(
        collection,
        [1.0, 0.0, 0.0],
        k=3,
        search_type='hybrid',
        query_text='AUTH-4017',
        vector_weight=0.98,
    )
    assert lexical_heavy['ids'][0][0] == 'lex_hit'
    assert vector_heavy['ids'][0][0] == 'vec_hit'
