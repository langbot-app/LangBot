"""Read-only Host tool contract across grants, budgets and partial failures."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.agent.runner.knowledge_lookup import lookup_tool, lookup, receipt


def _base(kb_id, *operations):
    return {'kb_id': kb_id, 'operations': list(operations), 'kb_name': 'Manual'}


def _api(knowledge_bases):
    return SimpleNamespace(bases=knowledge_bases, retrieve_knowledge=AsyncMock(), read_knowledge_base=AsyncMock())


def _tool(api, config):
    item = lookup_tool(config, api.bases, ['detail', 'call'])

    async def invoke(**args):
        return await lookup(
            config,
            api.bases,
            item['parameters']['properties'],
            args,
            retrieve=api.retrieve_knowledge,
            read=api.read_knowledge_base,
            rerank=None,
        )

    return SimpleNamespace(parameters=item['parameters'], func=invoke)


def _config(*ids):
    return {'knowledge-tool-enabled': True, 'knowledge-bases': list(ids)}


@pytest.mark.parametrize('value', [None, False, 'true', 1])
def test_lookup_requires_opt_in_and_grants(value):
    bases = [_base('a', 'retrieve'), _base('b', 'list')]
    assert lookup_tool({**_config('a'), 'knowledge-tool-enabled': value}, bases, ['call']) is None
    assert lookup_tool(_config('a'), bases, ['detail']) is None
    assert lookup_tool(_config('b', 'missing'), bases, ['call']) is None
    assert lookup_tool(_config(), bases, ['call']) is None


async def test_listed_bases_intersect_all_three_grants():
    api = _api(
        [_base('a', 'list', 'retrieve'), _base('b', 'list'), _base('c', 'retrieve'), _base('d', 'list', 'retrieve')]
    )
    tool = _tool(api, _config('a', 'b', 'c', 'other'))
    assert await tool.func(action='list') == {'bases': [{'kb_id': 'a', 'name': 'Manual'}]}
    for key in ['other', 'd', 'b']:
        assert 'error' in await tool.func(action='read', kb_id=key, chunk_id='c')
    api.read_knowledge_base.assert_not_awaited()


async def test_search_keeps_empty_and_exact_fit_results_unchanged():
    api = _api(knowledge_bases=[_base('a', 'retrieve')])
    hit = {'kb_id': 'a', 'chunk_id': 'hit', 'document_id': None, 'document_name': None, 'text': 'ok'}
    expected = {'results': [hit], 'failed_kb_ids': []}
    budget = len(json.dumps(expected))
    api.retrieve_knowledge.side_effect = [[], [{'id': 'hit', 'content': 'ok'}]]
    tool = _tool(api, {**_config('a'), 'max-tool-result-chars': budget})
    assert await tool.func(action='search', query_text='q') == {'results': [], 'failed_kb_ids': []}
    assert await tool.func(action='search', query_text='q') == expected


@pytest.mark.parametrize('budget', [160, 43, 19, 1])
async def test_search_with_limited_room_never_splits_identifiers(budget):
    api = _api(knowledge_bases=[_base('a', 'retrieve'), _base('b', 'retrieve')])
    api.retrieve_knowledge.side_effect = [
        RuntimeError('private'),
        [
            {'id': 'hit', 'content': 'first', 'metadata': {'document_name': 'x' * 500}},
            {'id': 'other', 'content': 'second'},
        ],
    ]
    tool = _tool(api, {**_config('a', 'b'), 'max-tool-result-chars': budget})
    result = await tool.func(action='search', query_text='q')
    assert receipt('search', result) == {'action': 'search', 'count': int(budget == 160), 'failed': True}
    if budget == 1:
        assert result == {'error': 'budget'}
        return
    assert len(json.dumps(result, ensure_ascii=False)) <= budget
    if budget >= 43:
        assert result['failed_kb_ids'] == ['a']
    if budget == 160:
        assert result['truncated'] is True
        assert [hit['chunk_id'] for hit in result['results']] == ['hit']
    else:
        assert 'budget' in result['error']


async def test_large_document_page_keeps_valid_model_json_and_resumes_at_first_omitted_passage():
    bases = [_base('selected', 'retrieve', 'list')]
    api = _api(bases)
    rows = [{'chunk_id': str(i), 'position': i, 'text': '界' * 4096} for i in range(8)]

    async def page(kb_id, *, document_id, offset):
        return {'document_id': document_id, 'items': rows[offset:], 'next_offset': None}

    api.read_knowledge_base = page
    tool = _tool(api, _config('selected'))

    async def read(offset):
        result = await tool.func(action='read', kb_id='selected', document_id='doc', offset=offset)
        assert len(json.dumps(result, ensure_ascii=False)) <= 20000
        return result

    first = await read(3)
    assert first['next_offset'] == 7
    last = await read(first['next_offset'])
    assert first['items'] + last['items'] == rows[3:]
    assert last['next_offset'] is None


async def test_escaped_passage_continuation_keeps_absolute_character_offset():
    api = _api(knowledge_bases=[_base('a', 'retrieve')])
    text = '"\\\n' * 100
    api.read_knowledge_base = AsyncMock(
        return_value={'document_id': 'doc', 'items': [{'chunk_id': 'id', 'text': text}], 'next_offset': None}
    )
    tool = _tool(api, {**_config('a'), 'max-tool-result-chars': 240})
    result = await tool.func(action='read', kb_id='a', chunk_id='id', window=0, text_offset=4096)
    assert len(json.dumps(result, ensure_ascii=False)) <= 240
    item = result['items'][0]
    assert 0 < len(item['text']) < len(text)
    assert item['text'] == text[: item['next_text_offset'] - 4096]


async def test_retrieve_grant_enables_search_and_read_without_listing():
    api = _api(knowledge_bases=[_base('a', 'retrieve'), _base('b', 'retrieve')])
    api.retrieve_knowledge.side_effect = [RuntimeError('private provider details'), [{'id': 'hit', 'content': 'ok'}]]
    tool = _tool(api, _config('a', 'b'))
    assert tool.parameters['properties']['action']['enum'] == ['search', 'read', 'read_figure']
    assert 'chunk_id' in tool.parameters['properties']
    assert 'error' in await tool.func(action='list')
    api.read_knowledge_base = AsyncMock(return_value={'items': [{'text': 'passage'}]})
    assert await tool.func(action='read', kb_id='b', chunk_id='hit') == {'items': [{'text': 'passage'}]}
    api.read_knowledge_base.assert_awaited_once_with('b', chunk_id='hit')
    result = await tool.func(action='search', query_text='query')
    assert result['failed_kb_ids'] == ['a']
    assert result['results'][0]['kb_id'] == 'b'
    assert 'private' not in str(result)


@pytest.mark.parametrize(
    'arguments',
    [
        {'action': 'edit'},
        {'action': 'search', 'kb_id': 'unselected', 'query_text': 'a'},
        {'action': 'search', 'kb_id': 'ungranted', 'query_text': 'a'},
        {'action': 'search', 'query_text': ' '},
        {'action': 'search', 'top_k': True, 'query_text': 'a'},
        {'action': 'search', 'top_k': 11, 'query_text': 'a'},
        {'action': 'search', 'query_text': 'a', 'run_id': 'other'},
        {'action': 'read', 'kb_id': 'unselected', 'chunk_id': 'x'},
        {'action': 'read', 'kb_id': 'a', 'document_id': 'x', 'window': 0},
        {'action': 'read', 'kb_id': 'a', 'document_id': 'x', 'chunk_id': 'y'},
        {'action': 'read', 'kb_id': 'a', 'document_id': 'x', 'limit': 11},
        {'action': 'read', 'kb_id': 'a', 'document_id': 'x', 'offset': False},
        {'action': 'read', 'kb_id': 'a', 'chunk_id': 'x', 'window': 4},
        {'action': 'read', 'kb_id': 'a', 'chunk_id': 'x', 'text_offset': 1},
    ],
)
async def test_denied_targets_and_malformed_arguments_never_reach_host(arguments):
    api = _api(knowledge_bases=[_base('a', 'retrieve'), _base('unselected', 'retrieve')])
    api.read_knowledge_base = AsyncMock()
    tool = _tool(api, _config('a', 'ungranted'))
    assert 'error' in await tool.func(**arguments)
    api.read_knowledge_base.assert_not_awaited()
    api.retrieve_knowledge.assert_not_awaited()


async def test_unsupported_reads_do_not_leak_host_details_and_cancellation_propagates():
    api = _api(knowledge_bases=[_base('a', 'retrieve')])
    api.read_knowledge_base = AsyncMock(side_effect=[ValueError('private'), asyncio.CancelledError()])
    tool = _tool(api, _config('a'))
    result = await tool.func(action='read', kb_id='a', chunk_id='hit')
    assert 'search' in result['error'] and 'private' not in result['error']
    with pytest.raises(asyncio.CancelledError):
        await tool.func(action='read', kb_id='a', chunk_id='hit')


async def test_subset_is_validated_before_any_lookup():
    api = _api(knowledge_bases=[_base(k, 'retrieve') for k in 'abcd'])
    tool = _tool(api, _config('a', 'b', 'c'))
    for ids in ([], ['a', 'd'], ['a', 'missing'], ['a', 'a'], None, 'a', [{}]):
        assert 'error' in await tool.func(action='search', query_text='q', kb_ids=ids)
    assert 'error' in await tool.func(action='search', query_text='q', kb_ids=['a'], kb_id='b')
    api.retrieve_knowledge.assert_not_awaited()
    api.retrieve_knowledge.side_effect = [[{'id': 'c1', 'content': 'only C'}], TimeoutError()]
    result = await tool.func(action='search', query_text='q', kb_ids=['c', 'a'])
    assert [c.kwargs['kb_id'] for c in api.retrieve_knowledge.await_args_list] == ['c', 'a']
    assert result['failed_kb_ids'] == ['a']
    assert result['results'][0]['text'] == 'only C'


async def test_read_figure_requires_active_lookup_grant_and_current_offer(monkeypatch):
    from langbot.pkg.agent.runner import knowledge_lookup, knowledge_tools
    from langbot.pkg.rag.knowledge.vision import FigureOffer, _Hit

    config = _config('kb')
    tool = lookup_tool(config, [_base('kb', 'retrieve')], ['call'])
    assert 'read_figure' in tool['parameters']['properties']['action']['enum']
    session = {
        'run_id': 'run',
        'authorization': {'workspace_id': 'workspace', 'knowledge_config': config, 'resources': {'tools': [tool]}},
        'figure_offers': {'fig-current': FigureOffer(_Hit('kb', 'file', 'chunk', 'text'), 1, 'artifact')},
    }
    registry = SimpleNamespace(get=AsyncMock(return_value=session), is_resource_allowed=lambda *args: True)
    monkeypatch.setattr(knowledge_tools, 'get_session_registry', lambda: registry)
    monkeypatch.setattr(knowledge_lookup, 'get_session_registry', lambda: registry)

    async def choose(ref, **kwargs):
        return await knowledge_tools.execute_knowledge_tool(
            None,
            SimpleNamespace(workspace_uuid='workspace'),
            session,
            None,
            'knowledge',
            {'action': 'read_figure', 'figure_ref': ref, **kwargs},
        )

    assert 'error' in await choose('fig-previous')
    assert 'error' in await choose('fig-current', kb_id='other')
    assert await choose('fig-current') == {'selected_figure': 'fig-current'}
    assert session['selected_figures'] == {'fig-current'}
    registry.is_resource_allowed = lambda *args: False
    assert 'error' in await choose('fig-current')
    registry.get.return_value = None
    with pytest.raises(PermissionError):
        await choose('fig-current')
