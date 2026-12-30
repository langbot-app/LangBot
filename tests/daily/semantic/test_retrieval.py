"""Exercise LangRAG's public retrieval path against a small, deterministic collection."""

from types import SimpleNamespace

import pytest
from hypothesis import example, given, strategies as st
from langbot_plugin.api.entities.builtin.rag import RetrievalContext

from benchmarks.state_fixture import attach_installation_state
from components.knowledge_engine.langrag import LangRAG
from tests.daily.semantic import semantic_examples

pytestmark = pytest.mark.daily_semantic


async def retrieve(host, *, creation=None, **options):
    engine = LangRAG()
    engine.plugin = await attach_installation_state(host)
    context = RetrievalContext(
        query='original',
        knowledge_base_id='library',
        collection_id='edition',
        creation_settings=creation or {},
        retrieval_settings=options,
    )
    return (await engine.retrieve(context)).results


# Every query includes a shared chunk. The small distance range also produces
# ties both within a chunk's history and between different chunks.
distances = st.dictionaries(st.integers(1, 6), st.integers(0, 9), max_size=5)
batch = st.tuples(st.integers(0, 9), distances)


@pytest.mark.contract('semantic_rewrite_top_k')
@semantic_examples
@given(
    st.sampled_from(['multi_query', 'step_back']),
    st.booleans(),
    st.integers(1, 5),
    batch,
    batch,
    batch,
)
@example('multi_query', False, 2, (8, {1: 2}), (1, {2: 3}), (9, {}))
@example('step_back', True, 2, (8, {1: 2}), (1, {2: 3}), (9, {}))
async def test_rewrites_rank_distinct_chunks_with_the_winning_source(strategy, with_score, k, original, first, second):
    queries = {'original': original, 'first': first}
    if strategy == 'multi_query':
        queries['second'] = second
    candidates = []

    async def rewrite(model, messages):
        return SimpleNamespace(content='\n'.join(list(queries)[1:]))

    async def embed(model, texts):
        assert texts == list(queries)
        return [[i] for i in range(len(texts))]

    async def search(*, query_text, query_vector, top_k, collection_id, search_type, **kwargs):
        assert (top_k, collection_id, search_type) == (k, 'edition', 'vector')
        assert query_vector == [list(queries).index(query_text)]
        shared, others = queries[query_text]
        ranked = sorted({0: shared, **others}.items(), key=lambda pair: pair[1])[:k]
        rows = []
        for index, distance in ranked:
            key = f'part-{index}'
            text = f'{key} from {query_text}'
            candidates.append((key, distance, query_text, text))
            row = {'id': key, 'distance': distance, 'metadata': {'source': query_text, 'text': text}}
            if with_score:
                # A similarity score orders the shared hits in the opposite direction to distance.
                row['score'] = 1 - distance / 10
            rows.append(row)
        return rows

    hits = await retrieve(
        SimpleNamespace(invoke_llm=rewrite, invoke_embedding=embed, vector_search=search),
        creation={'embedding_model_uuid': 'embedding'},
        query_rewrite=strategy,
        rewrite_llm_model_uuid='rewrite',
        search_type='vector',
        top_k=k,
    )
    assert {source for _, _, source, _ in candidates} == set(queries)
    # Use a global sort, retaining first appearance for ties in the final ranking.
    ids = [row[0] for row in candidates]
    winners = {}
    for row in sorted(candidates, key=lambda item: (item[1], ids.index(item[0]))):
        winners.setdefault(row[0], row)
    actual = [(hit.id, hit.distance, hit.metadata['source'], hit.content[0].text) for hit in hits]
    assert actual == list(winners.values())[:k]
    assert all(hit.score == (1 - hit.distance / 10 if with_score else None) for hit in hits)


@pytest.mark.contract('semantic_rerank_order')
@semantic_examples
@given(st.integers(1, 4), st.lists(st.tuples(st.integers(-1, 12), st.integers(0, 9)), max_size=15))
@example(3, [(2, 3), (2, 8), (1, 3), (99, 9)])
async def test_partial_reranking_preserves_candidate_identity_and_backfills_in_source_order(k, votes):
    documents = [f'passage {i}' for i in range(3 * k)]
    requests = []

    async def search(*, top_k, **kwargs):
        assert top_k == len(documents)
        return [{'id': str(i), 'distance': i, 'metadata': {'text': text}} for i, text in enumerate(documents)]

    async def rank(model, query, passages, *, top_k):
        requests.append((model, query, passages, top_k))
        return [{'index': i, 'relevance_score': score} for i, score in votes]

    hits = await retrieve(
        SimpleNamespace(vector_search=search, invoke_rerank=rank),
        top_k=k,
        rerank='rerank_model',
        rerank_model_uuid='rank',
    )
    assert requests == [('rank', 'original', documents, k)]
    # Rank by each candidate's strongest vote, breaking ties at its first
    # occurrence with that score. Unscored candidates follow the original order.
    priorities = {}
    for i in range(len(documents)):
        matches = [(-score, n) for n, (index, score) in enumerate(votes) if index == i]
        priorities[i] = min(matches, default=(1, i))
    expected = sorted(priorities, key=priorities.get)[:k]
    assert [(hit.id, hit.content[0].text) for hit in hits] == [(str(i), documents[i]) for i in expected]
    assert [hit.score for hit in hits] == [-priorities[i][0] if priorities[i][0] <= 0 else None for i in expected]


@pytest.mark.contract('semantic_context_window')
@semantic_examples
@given(st.integers(0, 8), st.integers(0, 8), st.integers(1, 4), st.integers(1, 5))
async def test_paged_context_matches_direct_lookup_and_excludes_old_generations(left, right, window, page_size):
    lines = [f'current passage {i}' for i in range(left + right + 1)]
    # Return old versions before the current ones, in reverse document order.
    rows = [
        {'id': f'{version}_{i}', 'document': f'{version} passage {i}'}
        for version in ('stale', 'current')
        for i in reversed(range(len(lines)))
    ]

    async def search(**kwargs):
        metadata = {'document_id': 'guide', 'index_generation': 'current', 'chunk_index': left, 'text': lines[left]}
        return [{'id': f'current_{left}', 'distance': 0, 'metadata': metadata}]

    async def direct(collection_id, ids):
        assert collection_id == 'edition'
        return [row for row in rows if row['id'] in ids]

    async def paged(collection_id, filters, offset, limit):
        assert collection_id == 'edition' and filters['file_id'] == 'guide'
        indices = filters['chunk_index']['$in']
        visible = [row for row in rows if int(row['id'].split('_')[1]) in indices]
        return {'items': visible[offset : offset + min(page_size, limit)], 'total': len(visible)}

    previous = lines[max(0, left - window) : left]
    following = lines[left + 1 : left + 1 + window]
    for lookup in ({'vector_get_by_ids': direct}, {'vector_list': paged}):
        (hit,) = await retrieve(SimpleNamespace(vector_search=search, **lookup), top_k=1, context_window=window)
        assert hit.metadata.get('context_before', '').splitlines() == previous
        assert hit.metadata.get('context_after', '').splitlines() == following
        rendered = hit.content[0].text.splitlines()
        assert [line for line in rendered if 'passage' in line] == [*previous, lines[left], *following]
