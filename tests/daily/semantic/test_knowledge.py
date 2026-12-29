"""Compare LocalAgent's model-facing messages with independent in-memory sources."""

import json
from types import SimpleNamespace

from hypothesis import example, given, strategies as st
from langbot_plugin.api.entities.builtin.runner.resources import KnowledgeBaseResource
import pytest

from pkg.agent_core import LangBotToolExecutor, ToolCallRequest
from pkg.knowledge_tool import build_knowledge_tool
from tests.daily.semantic import semantic_examples

pytestmark = pytest.mark.daily_semantic


TEXT = st.text(alphabet='aB中🚚é\u0301"\\\t\n', min_size=1, max_size=24)


def _executor(bases, budget, *, retrieve=None, rerank=None, rerank_limit=5, read=None):
    grants = [KnowledgeBaseResource(kb_id=key, operations=['retrieve']) for key in bases]
    api = SimpleNamespace(
        get_allowed_knowledge_bases=lambda: grants,
        retrieve_knowledge=retrieve,
        invoke_rerank=rerank,
        read_knowledge_base=read,
    )
    config = {
        'knowledge-tool-enabled': True,
        'knowledge-bases': list(bases),
        'max-tool-result-chars': budget,
        'rerank-model': 'ranker' if rerank else None,
        'rerank-top-k': rerank_limit,
    }
    tool = build_knowledge_tool(api, config, set())
    executor = LangBotToolExecutor(api, {'knowledge'}, max_result_chars=budget)
    executor.local_tools['knowledge'] = tool.func
    return executor


async def _message(executor, action, **kwargs):
    request = ToolCallRequest('lookup', 'knowledge', json.dumps({'action': action, **kwargs}))
    outcome = await executor.execute(executor.prepare(request))
    assert outcome.error is None
    message = outcome.message
    assert (message.role, message.tool_call_id) == ('tool', 'lookup')
    assert len(message.content) <= executor.max_result_chars
    data = json.loads(message.content)
    rows = data['results' if action == 'search' else 'items']
    assert outcome.event_result == {'action': action, 'count': len(rows), 'failed': bool(data.get('failed_kb_ids'))}
    return data


@pytest.mark.contract('semantic_knowledge_search')
@semantic_examples
@given(
    order=st.permutations(['a', 'b', 'c']),
    failure=st.sampled_from([None, 'a', 'b', 'c']),
    text=TEXT,
    repeats=st.integers(1, 50),
    budget=st.integers(400, 1200),
)
@example(order=['c', 'a', 'b'], failure='a', text='中🚚"\\\n', repeats=50, budget=400)
async def test_search_preserves_ranked_sources_and_failed_bases(order, failure, text, repeats, budget):
    # Reserve enough space for all three identities even at the minimum budget.
    sources = {key: key + text * repeats for key in order if key != failure}
    calls = []

    async def retrieve(*, kb_id, query_text, top_k):
        calls.append((kb_id, query_text, top_k))
        if kb_id == failure:
            raise RuntimeError('offline')
        return [{'id': 'chunk-' + kb_id, 'content': sources[kb_id], 'metadata': {'file_id': 'doc-' + kb_id}}]

    executor = _executor(order, budget, retrieve=retrieve)
    result = await _message(executor, 'search', query_text='route', top_k=3)
    assert calls == [(key, 'route', 3) for key in order]
    assert result['failed_kb_ids'] == ([failure] if failure else [])
    clipped = False
    for hit, (key, original) in zip(result['results'], sources.items(), strict=True):
        assert (hit['kb_id'], hit['chunk_id'], hit['document_id']) == (key, 'chunk-' + key, 'doc-' + key)
        assert hit['text'] and original.startswith(hit['text'])
        clipped |= hit['text'] != original
    assert result.get('truncated', False) == clipped


@pytest.mark.contract('semantic_knowledge_rerank')
@semantic_examples
@given(order=st.permutations([0, 1, 2]), limit=st.integers(1, 3), suffix=TEXT)
async def test_reranking_indexes_distinct_passages_and_moves_their_sources_together(order, limit, suffix):
    passages = [('a', 'shared', 'Straße West'), ('a', 'first', 'Bay ' + suffix), ('b', 'second', 'Port ' + suffix)]

    async def retrieve(*, kb_id, **kwargs):
        rows = [{'id': key, 'content': body} for base, key, body in passages if kb_id == base]
        if kb_id == 'b':
            rows.insert(0, {'id': 'duplicate', 'content': '  STRASSE\twest '})
        return rows

    requests = []

    async def rerank(*, documents, top_k, **kwargs):
        requests.append((documents, top_k))
        return [{'index': i, 'score': 1 / (pos + 1)} for pos, i in enumerate(order[:top_k])]

    executor = _executor(['a', 'b'], 1000, retrieve=retrieve, rerank=rerank, rerank_limit=limit)
    result = await _message(executor, 'search', query_text='warehouse', top_k=3)
    assert requests == [([text for _, _, text in passages], limit)]
    actual = [(hit['kb_id'], hit['chunk_id'], hit['text']) for hit in result['results']]
    assert actual == [passages[i] for i in order[:limit]]


@pytest.mark.contract('semantic_knowledge_read')
@semantic_examples
@given(
    parts=st.lists(TEXT, min_size=2, max_size=6),
    repeats=st.integers(1, 40),
    limit=st.integers(1, 5),
    budget=st.integers(220, 550),
)
@example(parts=['沪🛳"\\\n', 'a\t', 'é\u0301'], repeats=40, limit=3, budget=220)
async def test_document_and_text_offsets_reconstruct_every_passage(parts, repeats, limit, budget):
    original = [part * repeats for part in parts]

    async def read(kb_id, *, document_id=None, chunk_id=None, offset=0, limit=1, text_offset=0, window=0):
        assert kb_id == 'a'
        if chunk_id is not None:
            assert document_id is None and window == 0
            offset = int(chunk_id)
        else:
            assert document_id == 'doc'
        end = min(offset + limit, len(original))
        items = [{'chunk_id': str(i), 'position': i, 'text': original[i][text_offset:]} for i in range(offset, end)]
        return {'document_id': 'doc', 'items': items, 'next_offset': end if end < len(original) else None}

    executor = _executor(['a'], budget, read=read)
    restored = []
    while len(restored) < len(original):
        page = await _message(executor, 'read', kb_id='a', document_id='doc', offset=len(restored), limit=limit)
        assert page['document_id'] == 'doc' and 0 < len(page['items']) <= limit
        for row in page['items']:
            i = len(restored)
            text = ''
            while True:
                assert (row['chunk_id'], row['position']) == (str(i), i)
                assert row['text']
                text += row['text']
                assert original[i].startswith(text)
                cursor = row.get('next_text_offset')
                if cursor is None:
                    break
                assert cursor == len(text) < len(original[i])
                more = await _message(executor, 'read', kb_id='a', chunk_id=str(i), window=0, text_offset=cursor)
                (row,) = more['items']
            restored.append(text)
        assert page['next_offset'] == (len(restored) if len(restored) < len(original) else None)
    assert restored == original
