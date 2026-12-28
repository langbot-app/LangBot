"""Untrusted index results must never retain a foreign, missing or duplicate row."""

import pytest

from langbot.pkg.rag.knowledge.incremental import Revision, reuse_plan


@pytest.mark.parametrize(
    'ranges',
    [
        [[-1, 0, 1]],
        [[0, -1, 1]],
        [[0, 0, 0]],
        [[0, 0, 4]],
        [[0, 2, 2]],
        [[0, 0, 1], [0, 1, 1]],
        [[0, 0, 2], [1, 1, 1]],
        [[2, 0, 1]],
        [[False, 0, 1]],
        [[0, 0]],
        'not a list',
    ],
)
def test_invalid_ranges(ranges):
    revision = Revision('draft', None)
    result = {'chunks_created': 3, 'metadata': {'reused_chunks': ranges}}
    with pytest.raises(ValueError):
        reuse_plan(revision, result, ['first', 'second', 'missing'], [['a', 1], ['b', 2], ['', 1]])
    assert revision.retained is None


def test_legacy_plugin_and_valid_reordering():
    revision = Revision('draft', None)
    reuse_plan(revision, {'chunks_created': 3}, [], [])
    assert revision.retained is None
    result = {'chunks_created': 4, 'metadata': {'reused_chunks': [[1, 0, 2], [0, 3, 1]]}}
    reuse_plan(revision, result, ['first', 'second', 'third'], [['a', 1], ['b', 2], ['c', 3]])
    assert revision.retained == {'second': 0, 'third': 1, 'first': 3}
    assert revision.total == 4


def test_missing_ranges_require_all_announced_rows():
    revision = Revision('draft', None)
    reuse_plan(revision, {'chunks_created': 3}, ['existing'], [['a', 1]])
    assert revision.retained == {} and revision.total == 3


@pytest.mark.asyncio
async def test_embedding_identity_matches_database_and_normalizes_new_model_defaults():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from langbot.pkg.rag.knowledge.incremental import embedding_signature

    provider = SimpleNamespace(uuid='provider', requester='openai', base_url='test')
    model = SimpleNamespace(
        model_entity=SimpleNamespace(uuid='model', name='embeddings', extra_args=None),
        provider=SimpleNamespace(provider_entity=provider),
    )
    row = ('model', 'embeddings', {}, 'm1', 'provider', 'openai', 'test', 'p1')
    ap = SimpleNamespace(
        model_mgr=SimpleNamespace(get_embedding_model_by_uuid=AsyncMock(return_value=model)),
        vector_db_mgr=SimpleNamespace(supports_chunk_reuse=AsyncMock(return_value=True)),
        persistence_mgr=SimpleNamespace(execute_async=AsyncMock(return_value=Mock(first=lambda: row))),
    )
    context = SimpleNamespace(workspace_uuid='workspace')
    kb = SimpleNamespace(
        retrieval_mode='hybrid', creation_settings={'embedding_model_uuid': 'model'}, vector_index_state={}
    )
    first = await embedding_signature(ap, context, kb)
    assert first
    model.model_entity.extra_args = {}
    assert await embedding_signature(ap, context, kb) == first
    kb.vector_index_state = {'epoch': 'rebuilt'}
    assert await embedding_signature(ap, context, kb) != first
    provider.base_url = 'different'
    with pytest.raises(ValueError, match='active embedding model'):
        await embedding_signature(ap, context, kb)
    ap.vector_db_mgr.supports_chunk_reuse.return_value = False
    assert await embedding_signature(ap, context, kb) is None
