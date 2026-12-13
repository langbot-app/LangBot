"""Host knowledge tools honor the resolved run scope and preserve retrieval provenance."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.rag.context import RetrievalResultEntry

from langbot.pkg.agent.runner.knowledge_retrieval import read_passages, search
from langbot.pkg.api.context import ExecutionContext


pytestmark = pytest.mark.asyncio
EXECUTION = ExecutionContext(instance_uuid='instance', workspace_uuid='workspace', placement_generation=1)


def _app(**bases):
    async def lookup(context, kb_id):
        assert context is EXECUTION
        return bases.get(kb_id)

    return SimpleNamespace(rag_mgr=SimpleNamespace(get_knowledge_base_by_uuid=AsyncMock(side_effect=lookup)))


def _hit(chunk, distance):
    return RetrievalResultEntry(
        id=chunk,
        content=[{'type': 'text', 'text': '标题 ' + chunk}],
        metadata={'knowledge_base_id': 'stale', 'file_id': 'guide', 'page': 4},
        distance=distance,
    )


async def test_search_ranks_across_selected_bases_and_keeps_visible_hit_identity():
    source = _hit('second', 0.2)
    primary = SimpleNamespace(retrieve=AsyncMock(return_value=[source, _hit('last', 0.6)]))
    other = SimpleNamespace(retrieve=AsyncMock(return_value=[_hit('first', 0.1)]))
    app = _app(a=primary, b=other)
    query = SimpleNamespace(
        session=SimpleNamespace(launcher_type=SimpleNamespace(value='group'), launcher_id='chat'),
        sender_id=99,
        bot_uuid='bot',
    )
    hits = await search(
        app,
        EXECUTION,
        {'kb_uuid': ' a ', 'kb_uuids': ['b', 'a'], 'query_text': ' 路线 ', 'top_k': 2},
        ['a', 'b', 'c'],
        query=query,
    )
    assert [(hit['id'], hit['metadata']['knowledge_base_id']) for hit in hits] == [('first', 'b'), ('second', 'a')]
    assert [hit.chunk_id for hit in query._kb_hits] == ['first', 'second']
    assert source.metadata['knowledge_base_id'] == 'stale'
    assert hits[1]['metadata']['file_id'] == 'guide' and hits[1]['content'][0]['text'] == '标题 second'
    assert app.rag_mgr.get_knowledge_base_by_uuid.await_count == 2
    primary.retrieve.assert_awaited_once_with(
        EXECUTION,
        '路线',
        settings={'top_k': 2, 'filters': {}, 'session_name': 'group_chat', 'sender_id': '99', 'bot_uuid': 'bot'},
    )
    assert json.loads(json.dumps(hits, allow_nan=False)) == hits


async def test_search_distinguishes_a_miss_from_missing_or_failing_bases():
    base = SimpleNamespace(retrieve=AsyncMock(return_value=[]))
    app = _app(a=base, b=SimpleNamespace(retrieve=AsyncMock(side_effect=RuntimeError('provider details'))))
    assert await search(app, EXECUTION, {'query_text': 'q'}, ['a']) == 'No relevant documents found.'
    assert base.retrieve.await_args.kwargs['settings']['top_k'] == 5
    base.retrieve.return_value = [_hit('only', 0.1)]
    response = await search(app, EXECUTION, {'query_text': 'q'}, ['missing', 'a', 'b'])
    assert [item['id'] for item in response['results']] == ['only']
    assert [item['kb_id'] for item in response['failed_kbs']] == ['missing', 'b']
    assert 'provider details' not in json.dumps(response)
    assert (await search(app, EXECUTION, {'query_text': 'q', 'kb_uuid': 'b'}, ['a', 'b']))['results'] == []


@pytest.mark.parametrize(
    'selection',
    [
        {'kb_uuid': ' '},
        {'kb_uuids': []},
        {'kb_uuids': 'a'},
        {'kb_uuids': ['a', 1]},
        {'query_text': '  '},
        {'top_k': True},
        {'top_k': 0},
        {'top_k': 1.5},
        {'filters': {}},
    ],
)
async def test_search_rejects_bad_arguments_without_defaults(selection):
    app = _app()
    with pytest.raises(ValueError):
        await search(app, EXECUTION, {'query_text': 'q', **selection}, ['a'])
    app.rag_mgr.get_knowledge_base_by_uuid.assert_not_awaited()


async def test_scope_is_checked_before_any_knowledge_access():
    app = _app()
    with pytest.raises(PermissionError):
        await search(app, EXECUTION, {'query_text': 'q'}, [])
    with pytest.raises(PermissionError):
        await search(app, EXECUTION, {'query_text': 'q', 'kb_uuids': ['a', 'b']}, ['a'])
    with pytest.raises(PermissionError):
        await read_passages(app, EXECUTION, {'kb_uuid': 'b', 'chunk_id': 'chunk'}, ['a'])
    app.rag_mgr.get_knowledge_base_by_uuid.assert_not_awaited()


@pytest.mark.parametrize(
    'selection',
    [
        {},
        {'document_id': ' '},
        {'chunk_id': 'x', 'document_id': 'y'},
        {'chunk_id': 'x', 'limit': 2},
        {'document_id': 'd', 'window': 0},
        {'chunk_id': 'x', 'window': 4},
        {'chunk_id': 'x', 'window': True},
        {'document_id': 'd', 'limit': 11},
        {'document_id': 'd', 'offset': -1},
        {'chunk_id': 'x', 'text_offset': 3},
        {'document_id': 'd', 'kb_uuids': ['other']},
        {'document_id': 'd', 'query_id': 42},
    ],
)
async def test_read_checks_selection_and_page_bounds_before_querying(selection):
    app = _app()
    with pytest.raises(ValueError):
        await read_passages(app, EXECUTION, {'kb_uuid': 'a', **selection}, ['a'])
    app.rag_mgr.get_knowledge_base_by_uuid.assert_not_awaited()


async def test_read_routes_anchor_and_page_offsets_to_published_passages():
    page = {
        'document_id': 'doc',
        'items': [{'chunk_id': 'anchor', 'position': 1, 'text': 'source', 'next_text_offset': 4096}],
        'next_offset': 2,
    }
    kb = SimpleNamespace(read_passages=AsyncMock(return_value=page))
    query = SimpleNamespace()
    app = _app(a=kb)
    result = await read_passages(
        app,
        EXECUTION,
        {'kb_uuid': 'a', 'document_id': 'doc', 'offset': 1, 'limit': 1},
        ['a'],
        query=query,
    )
    kb.read_passages.assert_awaited_once_with(EXECUTION, document_id='doc', offset=1, limit=1)
    assert result == page
    assert query._kb_hits[0].file_id == 'doc' and query._kb_hits[0].kb_id == 'a'
    await read_passages(app, EXECUTION, {'kb_uuid': 'a', 'chunk_id': 'anchor', 'window': 0, 'text_offset': 4096}, ['a'])
    kb.read_passages.assert_awaited_with(EXECUTION, chunk_id='anchor', window=0, text_offset=4096)
