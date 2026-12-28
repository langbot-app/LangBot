"""Real local Chroma integration tests for SQLite FTS5 BM25 full-text and hybrid RRF search."""

import logging
from types import SimpleNamespace

import chromadb
import pytest

from langbot.pkg.core import app as _app  # noqa: F401 - Load Core before backend modules.
from langbot.pkg.vector.vdbs import chroma

pytestmark = pytest.mark.integration


def _make_backend(tmp_path):
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(data={'vdb': {'use': 'chroma'}}),
        logger=logging.getLogger(__name__),
    )
    return chroma.ChromaVectorDatabase(ap, base_path=str(tmp_path / 'chroma'))


@pytest.mark.asyncio
async def test_local_chroma_fulltext_bm25_and_hybrid_rrf(tmp_path):
    backend = _make_backend(tmp_path)
    try:
        await backend.add_embeddings(
            'docs',
            ids=['d1', 'd2', 'd3', 'd4'],
            embeddings_list=[
                [1.0, 0.0, 0.0],
                [0.9, 0.1, 0.0],
                [0.0, 1.0, 0.0],
                [0.1, 0.0, 0.9],
            ],
            metadatas=[
                {'tag': 'filler', 'file_id': 'f1'},
                {'tag': 'single', 'file_id': 'f2'},
                {'tag': 'multi', 'file_id': 'f3'},
                {'tag': 'zh', 'file_id': 'f4'},
            ],
            documents=[
                'General overview of cloud infrastructure and latency monitoring.',
                'Caroline discussed her Seattle travel plans.',
                'On 7 May 2023, Caroline joined an LGBTQ support conference in Seattle; AUTH-4017 resolved.',
                'OceanBase 内存参数配置指南：调整 memory_limit 与 system_memory 参数。',
            ],
        )

        # Multi-word case-insensitive natural-language full-text search
        fts = await backend.search(
            'docs',
            query_embedding=[],
            k=3,
            search_type='full_text',
            query_text='When did caroline join the lgbtq CONFERENCE?',
        )
        fts_ids = fts['ids'][0]
        fts_dists = fts['distances'][0]
        assert fts_ids[0] == 'd3'
        assert 'd2' in fts_ids
        assert 'd1' not in fts_ids
        assert fts_dists[0] == 0.0
        assert fts_dists == sorted(fts_dists)

        # CJK full-text query matches and ranks Chinese document first
        zh = await backend.search(
            'docs',
            query_embedding=[],
            k=2,
            search_type='full_text',
            query_text='怎么调整 memory_limit 内存参数？',
        )
        assert zh['ids'][0][0] == 'd4'

        # Metadata filter narrows full-text matches accurately
        filtered = await backend.search(
            'docs',
            query_embedding=[],
            k=3,
            search_type='full_text',
            query_text='Caroline Seattle',
            filter={'tag': 'single'},
        )
        assert filtered['ids'][0] == ['d2']

        # Hybrid RRF fuses vector ranking with exact lexical identifier match and honors vector_weight
        hyb_lexical = await backend.search(
            'docs',
            query_embedding=[1.0, 0.0, 0.0],
            k=3,
            search_type='hybrid',
            query_text='AUTH-4017',
            vector_weight=0.2,
        )
        assert hyb_lexical['ids'][0][0] == 'd3'

        hyb_vector = await backend.search(
            'docs',
            query_embedding=[1.0, 0.0, 0.0],
            k=3,
            search_type='hybrid',
            query_text='AUTH-4017',
            vector_weight=0.98,
        )
        assert hyb_vector['ids'][0][0] == 'd1'

        # Deletion stays synchronized with companion FTS5 index
        await backend.delete_by_file_id('docs', 'f3')
        after_delete = await backend.search(
            'docs',
            query_embedding=[],
            k=3,
            search_type='full_text',
            query_text='AUTH-4017',
        )
        assert after_delete['ids'][0] == []
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_local_chroma_hybrid_weight_endpoints(tmp_path):
    backend = _make_backend(tmp_path)
    try:
        await backend.add_embeddings(
            'docs',
            ids=['near', 'far'],
            embeddings_list=[[1.0, 0.0], [0.0, 1.0]],
            metadatas=[{'tag': 'a'}, {'tag': 'b'}],
            documents=['first apple', 'second grape'],
        )

        async def hybrid(text, weight, *, k=2, tag=None):
            return await backend.search(
                'docs',
                [1.0, 0.0],
                k=k,
                search_type='hybrid',
                query_text=text,
                vector_weight=weight,
                filter={'tag': tag} if tag else None,
            )

        keyword = await hybrid('grape', 0.0)
        assert keyword['ids'] == [['far']]
        assert keyword['documents'] == [['second grape']]
        assert keyword['metadatas'] == [[{'tag': 'b'}]]
        assert keyword['distances'] == [[0.0]]
        assert (await hybrid('grape', 0.0, tag='a'))['ids'] == [[]]
        for text in ('missing', '', '   '):
            assert (await hybrid(text, 0.0))['ids'] == [[]]

        vector = await backend.search('docs', [1.0, 0.0], k=2)
        vector_only = await hybrid('grape', 1.0)
        assert vector_only['ids'] == [['near', 'far']]
        assert vector_only['distances'] == vector['distances']
        assert (await hybrid('apple', 1.0, tag='b'))['ids'] == [['far']]
        assert (await hybrid('', 0.5))['ids'] == vector['ids']
        assert (await hybrid('', 1.0, k=0))['ids'] == [[]]
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_local_chroma_keyword_only_hybrid_ranks_before_limiting(tmp_path):
    backend = _make_backend(tmp_path)
    try:
        # Equal-length documents have increasing keyword frequency but decreasing vector similarity.
        await backend.add_embeddings(
            'docs',
            ids=['none', 'single', 'double', 'triple'],
            embeddings_list=[[1.0, 0.0], [0.9, 0.1], [0.5, 0.5], [0.0, 1.0]],
            metadatas=[{'file_id': 'f1'}, {'file_id': 'f2'}, {'file_id': 'f3'}, {'file_id': 'f4'}],
            documents=['apple pear plum', 'grape pear plum', 'grape grape plum', 'grape grape grape'],
        )

        for k, expected in [(2, ['triple', 'double']), (4, ['triple', 'double', 'single'])]:
            result = await backend.search(
                'docs', [1.0, 0.0], k=k, search_type='hybrid', query_text='grape', vector_weight=0.0
            )
            assert result['ids'] == [expected]
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_local_chroma_fts5_ranks_late_documents_without_insertion_truncation(tmp_path):
    """Verify FTS5 finds late-inserted documents beyond the old 2,000-row $regex truncation cap."""
    backend = _make_backend(tmp_path)
    try:
        total_fillers = 2100
        batch_size = 500
        for start in range(0, total_fillers, batch_size):
            end = min(start + batch_size, total_fillers)
            ids = [f'filler-{i}' for i in range(start, end)]
            embeddings = [[1.0, 0.0, 0.0] for _ in ids]
            metadatas = [{'file_id': f'ff-{i}'} for i in range(start, end)]
            documents = [f'Patients in cohort {i} showed baseline response in study.' for i in range(start, end)]
            await backend.add_embeddings('large', ids, embeddings, metadatas, documents)

        await backend.add_embeddings(
            'large',
            ids=['late-target'],
            embeddings_list=[[0.0, 1.0, 0.0]],
            metadatas=[{'file_id': 'target-file'}],
            documents=['Patients with Schimmelpenning-Feuerstein-Mims syndrome showed elevated plasma lactate.'],
        )

        fts = await backend.search(
            'large',
            query_embedding=[],
            k=5,
            search_type='full_text',
            query_text='Patients with Schimmelpenning-Feuerstein-Mims syndrome plasma lactate',
        )
        assert fts['ids'][0][0] == 'late-target'
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_filtered_fulltext_finds_match_below_global_cutoff(tmp_path):
    backend = _make_backend(tmp_path)
    try:
        for tag, text, count in [('excluded', 'needle needle', 500), ('included', 'unrelated', 499)]:
            await backend.add_embeddings(
                'docs',
                [f'{tag}-{i}' for i in range(count)],
                [[1.0, 0.0]] * count,
                [{'tag': tag}] * count,
                [text] * count,
            )
        await backend.add_embeddings(
            'docs', ['target'], [[1.0, 0.0]], [{'tag': 'included'}], ['needle in a much longer document']
        )

        async def filtered_ids():
            result = await backend.search(
                'docs', [], k=1, search_type='full_text', query_text='needle', filter={'tag': 'included'}
            )
            return result['ids'][0]

        assert await filtered_ids() == ['target']  # 500 allowed IDs
        await backend.add_embeddings('docs', ['extra'], [[1.0, 0.0]], [{'tag': 'included'}], ['unrelated'])
        assert await filtered_ids() == ['target']  # 501 allowed IDs
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_local_chroma_fts5_lazily_backfills_preexisting_collection(tmp_path):
    chroma_dir = tmp_path / 'chroma'
    raw_client = chromadb.PersistentClient(path=str(chroma_dir))
    raw_col = raw_client.get_or_create_collection(name='legacy')
    raw_col.upsert(
        ids=['legacy-1', 'legacy-2'],
        embeddings=[[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],
        metadatas=[{'file_id': 'lf1'}, {'file_id': 'lf2'}],
        documents=[
            'Unrelated weather bulletin.',
            'Caenorhabditis elegans exhibit 5% of learning capacity.',
        ],
    )

    backend = _make_backend(tmp_path)
    try:
        res = await backend.search(
            'legacy',
            query_embedding=[],
            k=2,
            search_type='full_text',
            query_text='Caenorhabditis elegans learning capacity',
        )
        assert res['ids'][0] == ['legacy-2']
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_local_chroma_fulltext_falls_back_to_contains_when_fts_unavailable(tmp_path):
    backend = _make_backend(tmp_path)
    try:
        await backend.add_embeddings(
            'fallback',
            ids=['d1'],
            embeddings_list=[[1.0, 0.0, 0.0]],
            metadatas=[{'k': 'v'}],
            documents=['exact token match here'],
        )
        backend._fts.available = False

        res = await backend.search(
            'fallback',
            query_embedding=[],
            k=3,
            search_type='full_text',
            query_text='exact token',
        )
        assert res['ids'][0] == ['d1']
    finally:
        await backend.close()
