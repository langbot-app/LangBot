"""Real local Chroma integration tests for full-text BM25 and hybrid RRF search."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
import logging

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
            {'tag': 'filler'},
            {'tag': 'single'},
            {'tag': 'multi'},
            {'tag': 'zh'},
        ],
        documents=[
            'General overview of cloud infrastructure and latency monitoring.',
            'Caroline discussed her Seattle travel plans.',
            'On 7 May 2023, Caroline joined an LGBTQ support conference in Seattle; AUTH-4017 resolved.',
            'OceanBase 内存参数配置指南：调整 memory_limit 与 system_memory 参数。',
        ],
    )

    # Multi-word case-insensitive natural-language full-text search (where old verbatim $contains returned 0 hits)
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


@pytest.mark.asyncio
async def test_local_chroma_fulltext_falls_back_to_contains_on_regex_error(tmp_path, monkeypatch):
    backend = _make_backend(tmp_path)
    col = await backend.get_or_create_collection('fallback')

    calls = []

    def fake_get(**kwargs):
        calls.append(kwargs)
        if 'where_document' in kwargs and '$regex' in kwargs['where_document']:
            raise RuntimeError('regex disabled')
        return {'ids': ['d1'], 'metadatas': [{'k': 'v'}], 'documents': ['exact token']}

    monkeypatch.setattr(col, 'get', fake_get)
    monkeypatch.setattr(backend, 'get_or_create_collection', AsyncMock(return_value=col))

    res = await backend.search(
        'fallback',
        query_embedding=[],
        k=3,
        search_type='full_text',
        query_text='exact token',
    )
    assert len(calls) == 2
    assert '$regex' in calls[0]['where_document']
    assert calls[1]['where_document'] == {'$contains': 'exact token'}
    assert res['ids'][0] == ['d1']
