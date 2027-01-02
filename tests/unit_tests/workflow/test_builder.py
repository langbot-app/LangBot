"""Workflows written as drafts: complete, checked, walked without touching anything, and kept when changed."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.service import workflow_builder as builder
from langbot.pkg.api.http.service.assistant_tools import execute_tool, review_call
from langbot.pkg.api.http.service.workflow import WorkflowService
from langbot.pkg.workflow import guide
from langbot.pkg.workflow.graph import CATALOG, validate

SCHEMA = [
    {'name': 'model', 'type': 'model-fallback-selector'},
    {'name': 'prompt', 'type': 'prompt-editor'},
    {'name': 'knowledge-bases', 'type': 'knowledge-base-multi-selector'},
    {'name': 'box-enabled', 'type': 'boolean'},
]
DEFAULTS = {
    'model': {'primary': '', 'fallbacks': []},
    'prompt': [{'role': 'system', 'content': 'hi'}],
    'knowledge-bases': [],
    'box-enabled': True,
}


def context(*permissions):
    return RequestContext(
        'i',
        1,
        'r',
        'user-token',
        PrincipalContext(PrincipalType.ACCOUNT, account_uuid='alice'),
        WorkspaceContext(
            'w', None, 'owner', frozenset(permissions or ('resource.view', 'resource.manage', 'runtime.operate'))
        ),
    )


@pytest.fixture
def ap():
    runner = SimpleNamespace(id=builder.LOCAL_AGENT, config_schema=SCHEMA)
    ap = SimpleNamespace(
        runner_registry=SimpleNamespace(
            get=AsyncMock(return_value=runner), list_runners=AsyncMock(return_value=[runner])
        ),
        pipeline_service=SimpleNamespace(
            _get_default_values_from_schema=lambda schema: json.loads(json.dumps(DEFAULTS))
        ),
        llm_model_service=SimpleNamespace(
            get_default_model=AsyncMock(return_value=None),
            get_llm_models=AsyncMock(
                return_value=[
                    # Listed, but no LangBot account is connected.
                    {'uuid': 'space', 'provider': {'requester': builder.LANGBOT_MODELS}},
                    {'uuid': 'm1', 'provider': {'requester': 'openai'}},
                ]
            ),
        ),
        tool_mgr=SimpleNamespace(
            get_tool_catalog=AsyncMock(
                return_value=[
                    {'name': 'search', 'source': 'plugin', 'source_id': 'a/b', 'description': 'Find', 'parameters': {}}
                ]
            )
        ),
        knowledge_service=SimpleNamespace(
            get_knowledge_base=AsyncMock(side_effect=lambda c, u: {'uuid': u} if u == 'kb' else None)
        ),
        bot_service=SimpleNamespace(get_bots=AsyncMock(return_value=[{'uuid': 'bot'}])),
        box_service=None,
        platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(side_effect=AssertionError('reached a bot'))),
        model_mgr=SimpleNamespace(get_model_by_uuid=AsyncMock(side_effect=AssertionError('called a model'))),
    )
    ap.workflow_service = WorkflowService(ap)
    ap.workflow_service.validate_graph = AsyncMock(side_effect=lambda c, graph: validate(graph))
    ap.workflow_service.get_workflow = AsyncMock(return_value=None)
    return ap


def node(ident, kind, /, **config):
    return {'id': ident, 'type': kind, 'name': ident, 'config': config}


def draft(*nodes, edges=None, **extra):
    chain = [{'from': a['id'], 'to': b['id']} for a, b in zip(nodes, nodes[1:])]
    return {'nodes': list(nodes), 'edges': chain if edges is None else edges, **extra}


START = node('start', 'start', type='message')


def test_every_step_is_explained_by_a_valid_example():
    assert set(guide.STEPS) == set(CATALOG)
    for kind, (_, _, outputs, example) in guide.STEPS.items():
        if kind in ('start', 'agent'):
            continue
        config = {**example, 'model_uuid': 'm'} if kind in ('llm', 'classify', 'extract') else example
        graph = {
            'nodes': [{'id': 'start', 'type': 'start', 'config': {'type': 'message'}}, node('x', kind, **config)],
            'edges': [{'from': 'start', 'to': 'x'}],
        }
        if kind == 'agent_receipt':
            dispatch = config['dispatch_id']
            graph['nodes'].insert(1, node(dispatch, 'dispatch_agent', **guide.STEPS['dispatch_agent'][3]))
            graph['edges'] = [{'from': 'start', 'to': dispatch}, {'from': dispatch, 'to': 'x'}]
        assert [i for i in validate(graph) if i['severity'] == 'error'] == [], kind
        for key in CATALOG[kind]['outputs']:
            assert key == 'error' or kind in ('remember', 'code') or key in outputs, (kind, key)


def test_the_guide_fits_into_one_tool_result():
    assert len(json.dumps(guide.overview())) < 9000
    assert len(json.dumps({kind: guide.step_guide(kind) for kind in guide.STEPS})) < 16000


async def test_agents_are_written_as_instructions_and_tools(ap):
    graph, issues = await builder.check(
        ap,
        context(),
        draft(
            START,
            node('a', 'agent', instructions='Be kind', input='{{ start.text }}', deliver='reply', tools=['search']),
        ),
    )
    assert issues == []
    agent = graph['nodes'][1]['config']['agent']
    values = agent['runner_config'][builder.LOCAL_AGENT]
    assert values['prompt'] == [{'role': 'system', 'content': 'Be kind'}]
    assert values['model']['primary'] == 'm1' and values['box-enabled'] is True
    assert agent['allowed_tools'] == ['search'] and 'instructions' not in graph['nodes'][1]['config']


async def test_changing_one_step_keeps_everything_else(ap):
    stored = {'uuid': 'u', 'name': 'n', 'updated_at': '1'}
    stored['graph'], _ = await builder.check(
        ap,
        context(),
        draft(
            START,
            node('a', 'agent', instructions='Old', input='x', tools=['search'], knowledge_bases=['kb']),
            node(
                'h',
                'http',
                url='https://e.com?token=abcdefgh1',
                headers=[{'key': 'Authorization', 'value': 'Bearer abcdefgh'}],
            ),
        ),
    )
    stored['graph']['nodes'][1]['position'] = {'x': 1, 'y': 2}
    stored['graph']['nodes'][1]['config']['agent']['runner_config'][builder.LOCAL_AGENT]['box-enabled'] = False
    shown = await builder.compact_graph(ap, context(), stored)
    assert 'abcdefgh' not in json.dumps(shown)
    by_id = {item['id']: item for item in shown['nodes']}
    assert by_id['a']['config']['instructions'] == 'Old' and by_id['a']['config']['tools'] == ['search']
    # Sent back as read, nothing changes.
    again, _ = await builder.check(ap, context(), {'nodes': shown['nodes']}, stored)
    assert again == stored['graph']
    changed, _ = await builder.check(
        ap, context(), {'nodes': [node('a', 'agent', instructions='New', input='x')]}, stored
    )
    agent = changed['nodes'][1]['config']['agent']
    assert agent['runner_config'][builder.LOCAL_AGENT]['prompt'][0]['content'] == 'New'
    assert agent['runner_config'][builder.LOCAL_AGENT]['box-enabled'] is False
    assert agent['runner_config'][builder.LOCAL_AGENT]['knowledge-bases'] == ['kb']
    assert agent['allowed_tools'] == ['search'] and changed['nodes'][1]['position'] == {'x': 1, 'y': 2}
    assert changed['nodes'][2] == stored['graph']['nodes'][2] and changed['edges'] == stored['graph']['edges']
    shown = builder.preview(changed, stored)
    assert [(row['id'], row['change']) for row in shown['steps']] == [
        ('start', 'kept'),
        ('a', 'changed'),
        ('h', 'kept'),
    ]
    removed, _ = await builder.check(ap, context(), {'remove': ['h']}, stored)
    assert removed['edges'] == [{'from': 'start', 'to': 'a'}]
    assert builder.preview(removed, stored)['steps'][-1]['change'] == 'removed'


async def test_problems_are_named_so_they_can_be_fixed(ap):
    _, issues = await builder.check(
        ap,
        context(),
        draft(
            START,
            node('t', 'tool', tool='nope', params={}),
            node(
                'a', 'agent', instructions='x', input='{{ later.text }}', tools=['ghost'], knowledge_bases=['missing']
            ),
            node('p', 'platform', action='event_respond_friend_request', params={'approve': True}),
            node('s', 'send', target_type='group', target_id='1', text='x', bot_uuid='other'),
            node('l', 'llm', prompt='x', model_uuid='space'),
        ),
    )
    found = {(item['node_id'], item.get('field')): item.get('message', '') for item in issues}
    assert 'nope' in found['t', 'tool'] and 'ghost' in found['a', 'tools']
    assert 'missing' in found['a', 'knowledge_bases'] and 'other' in found['s', 'bot_uuid']
    assert 'does not offer' in found['p', 'action'] and 'cannot be called' in found['l', 'model_uuid']
    assert any(item['code'] == 'ref_not_upstream' for item in issues if 'code' in item)
    for bad in (
        {'nodes': [{'id': 'a b', 'type': 'reply', 'config': {}}]},
        {'nodes': [{'id': 'a', 'type': 'magic', 'config': {}}]},
        draft(node('r', 'reply', text='x')),
        {'nodes': [START], 'remove': ['ghost']},
        {'nodes': [START, START]},
    ):
        with pytest.raises(builder.DraftError):
            await builder.check(ap, context(), bad)


BRANCHING = draft(
    START,
    node(
        'c',
        'classify',
        input='{{ start.text }}',
        categories=[{'id': 'buy', 'label': 'Buy'}, {'id': 'fix', 'label': 'Fix'}],
    ),
    node('h', 'http', method='POST', url='https://example.com', body='{{ start.text }}'),
    node('a', 'agent', instructions='x', input='{{ h.json.name }}', deliver='reply'),
    node('q', 'ask', text='Sure?', options=[{'id': 'y', 'label': 'Yes'}, {'id': 'n', 'label': 'No'}]),
    node('m', 'remember', scope='user', items=[{'key': 'n', 'op': 'increment', 'value': '1'}]),
    node('r', 'reply', text='Count {{ memory.user.n }} for {{ q.answer }}'),
    node('e', 'reply', text='else'),
    edges=[
        {'from': 'start', 'to': 'c'},
        {'from': 'c', 'to': 'h', 'branch': 'buy'},
        {'from': 'h', 'to': 'a'},
        {'from': 'c', 'to': 'q', 'branch': 'fix'},
        {'from': 'q', 'to': 'm', 'branch': 'y'},
        {'from': 'm', 'to': 'r'},
        {'from': 'c', 'to': 'e', 'branch': 'else'},
    ],
)


async def test_dry_runs_walk_every_branch_and_reach_nothing(ap):
    result = await execute_tool(
        ap,
        context(),
        'check_workflow',
        {
            **BRANCHING,
            'tests': [
                {'text': 'a', 'samples': {'h': {'json': {'name': 'Ada'}}}},
                {'text': 'b', 'samples': {'c': {'branch': 'fix'}}, 'memory': {'user': {'n': 4}}},
                {'text': 'c', 'samples': {'c': {'branch': 'else'}}},
                {'text': 'd', 'samples': {'c': {'branch': 'fix'}, 'q': {'branch': 'else'}}},
            ],
        },
    )
    assert result['ok'], result
    paths = [run['path'] for run in result['runs']]
    assert paths[0] == ['start', 'c:buy', 'h', 'a'] and paths[2] == ['start', 'c:else', 'e']
    assert paths[1] == ['start', 'c:fix', 'q:y', 'm', 'r'] and paths[3] == ['start', 'c:fix', 'q:else']
    assert result['runs'][1]['replies'] == ['Sure?', 'Count 5 for Yes']
    assert result['runs'][0]['replies'] == ['(a)']


async def test_every_start_is_walked_and_platforms_stay_out_of_it(ap):
    result = await execute_tool(
        ap,
        context(),
        'check_workflow',
        {
            'nodes': [
                START,
                node('r', 'reply', text='{{ start.sender_name }}'),
                node('j', 'start', type='event', events=['group.member_joined']),
                node('g', 'platform', action='event_get_group', params={}),
                node('w', 'reply', text='{{ j.event.member.nickname }} in {{ g.result.name }}'),
                node('d', 'start', type='schedule', cron='0 9 * * *', bot_uuid='bot', targets=[{'type': 'group', 'id': '9'}]),
                node('x', 'platform', action='platform_mute_member', bot_uuid='bot', params={'group_id': '1', 'user_id': '2', 'duration': '5'}),
                node('s', 'send', target_type='group', target_id='{{ d.chat_id }}', text='hi'),
                node('k', 'start', type='command', name='add', args=[{'name': 'what'}]),
                node('y', 'reply', text='added {{ k.args.what }}'),
            ],
            'edges': [
                {'from': 'start', 'to': 'r'}, {'from': 'j', 'to': 'g'}, {'from': 'g', 'to': 'w'},
                {'from': 'd', 'to': 'x'}, {'from': 'x', 'to': 's'}, {'from': 'k', 'to': 'y'},
            ],
            'tests': [
                {'start': 'j', 'event': {'member': {'id': '5', 'nickname': 'Neo'}, 'group': {'id': '1', 'name': 'Fans'}}},
                {'start': 'k', 'args': {'what': 'milk'}},
            ],
        },
    )  # fmt: skip
    assert result['ok'], result
    runs = {run['start']: run for run in result['runs']}
    assert set(runs) == {'start', 'j', 'd', 'k'} and all(run['ok'] for run in runs.values()), runs
    assert runs['j']['replies'][0].startswith('Neo in') and runs['k']['replies'] == ['added milk']
    assert runs['d']['replies'] == ['[group 9] hi']


async def test_a_broken_draft_is_never_offered_for_confirmation(ap):
    _, problem = await review_call(ap, context(), 'save_workflow', {**draft(START), 'name': ''[:0] or None})
    assert 'name' in problem['error']
    bad = {**draft(START, node('r', 'reply', text='{{ ghost.text }}')), 'name': 'x'}
    _, problem = await review_call(ap, context(), 'save_workflow', bad)
    assert problem['issues'][0]['node_id'] == 'r'
    good = {**draft(START, node('r', 'reply', text='hi')), 'name': 'Greeter'}
    shown, problem = await review_call(ap, context(), 'save_workflow', good)
    assert problem is None and shown['preview']['name'] == 'Greeter' and shown['preview']['in_use'] is False
    assert [row['id'] for row in shown['preview']['steps']] == ['start', 'r']


async def test_new_workflows_have_no_on_off_switch(ap):
    ap.application_api = SimpleNamespace(execute=AsyncMock(return_value={'workflow': {'uuid': 'new', 'name': 'G'}}))
    result = await execute_tool(
        ap,
        context(),
        'save_workflow',
        {
            **draft(START, node('r', 'reply', text='hi'), settings=[{'key': 'k', 'type': 'secret', 'value': ''}]),
            'name': 'G',
        },
    )
    name, _, payload = ap.application_api.execute.await_args.args
    assert name == 'workflow.create' and 'is_enabled' not in payload['workflow_data']
    assert 'is_enabled' not in result
    assert result['url'] == '/home/workflows?id=new' and result['secrets_to_fill_in'] == ['k']


async def test_a_workflow_changed_meanwhile_is_not_overwritten(ap):
    stored = {
        'uuid': '11111111-1111-1111-1111-111111111111',
        'name': 'n',
        'updated_at': '1',
        'graph': {'nodes': [START, node('old', 'reply', text='old')], 'edges': [{'from': 'start', 'to': 'old'}]},
    }
    ap.workflow_service.get_workflow = AsyncMock(return_value=stored)
    # A bot routes to it, so the confirmation says the change goes live.
    ap.workflow_service.bound_bots = AsyncMock(return_value=['Support bot'])
    ap.application_api = SimpleNamespace(
        execute=AsyncMock(return_value={'workflow': {'uuid': stored['uuid'], 'name': 'n'}})
    )
    change = {
        'workflow_uuid': stored['uuid'],
        'nodes': [node('r', 'reply', text='hi')],
        'edges': [{'from': 'start', 'to': 'r'}],
    }
    shown, problem = await review_call(ap, context(), 'save_workflow', change)
    assert problem is None and shown['preview']['updates'] and shown['preview']['in_use']
    stored['updated_at'] = '2'
    assert 'meantime' in (await execute_tool(ap, context(), 'save_workflow', shown))['error']
    ap.application_api.execute.assert_not_awaited()
    stored['updated_at'] = '1'
    await execute_tool(ap, context(), 'save_workflow', shown)
    assert 'is_enabled' not in ap.application_api.execute.await_args.args[2]['workflow_data']


async def test_operations_need_the_permission_of_whoever_asks(ap):
    ap.application_api = None
    body = draft(START, node('o', 'operation', operation='bot.delete', params={'bot_uuid': 'bot'}))
    result = await execute_tool(
        ap, context('resource.view', 'resource.manage', 'runtime.operate'), 'check_workflow', body
    )
    assert result['ok'] is True
    assert result['runs'][0]['path'] == ['start', 'o']
    from langbot.pkg.api.authz import AuthorizationError

    with pytest.raises(AuthorizationError):
        await execute_tool(ap, context('resource.view'), 'check_workflow', body)


async def test_topics_list_what_really_exists(ap):
    ap.application_api = None
    result = await execute_tool(
        ap, context(), 'workflow_guide', {'topics': ['agent', 'tools', 'events'], 'query': None}
    )
    assert result['tools'][0]['tool'] == 'search' and result['agent']['example']
    assert 'event_respond_friend_request' in result['events']['friend.request_received']['actions']
    assert 'step ask' in result['events']['message.edited']['actions']
    narrowed = await execute_tool(ap, context(), 'workflow_guide', {'topics': ['operations'], 'query': 'storage'})
    assert any(row['operation'] == 'execution.get_binary_storage' for row in narrowed['operations'])
    for name in ('platform_actions', 'operations'):
        assert len(json.dumps(await builder.topic(ap, context(), name))) < 16000
    actions = await builder.topic(ap, context(), 'platform_actions')
    friend = next(row for row in actions if row['action'] == 'event_respond_friend_request')
    assert friend['required'] == ['approve']


def test_preview_names_actions_and_events():
    graph = {
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {'type': 'event', 'events': ['group.member_joined']}},
            {'id': 'g', 'type': 'platform', 'config': {'action': 'event_get_group', 'params': {}}},
        ],
        'edges': [{'from': 'start', 'to': 'g'}],
    }
    start, action = builder.preview(graph)['steps']
    assert start['events'] == ['group.member_joined'] and start['detail'] == ''
    assert action['action']['en_US'] == 'Get current group' and action['detail'] == ''


@pytest.mark.parametrize(
    'nodes,edges,expected',
    [
        (['join', 'r'], [{'from': 'join', 'to': 'r'}], ['join', 'r']),
        (['join', 'r'], [{'from': 'start', 'to': 'r'}], ['start', 'join', 'r']),
        (['r'], [{'from': 'start', 'to': 'r'}], ['start', 'r']),
    ],
)
async def test_the_start_of_an_empty_workflow_gives_way(nodes, edges, expected):
    known = {
        'join': {'id': 'join', 'type': 'start', 'config': {'type': 'event', 'events': ['group.member_joined']}},
        'r': {'id': 'r', 'type': 'reply', 'config': {'text': 'Hi'}},
    }
    stored = {'graph': {'nodes': [{'id': 'start', 'type': 'start', 'config': {}}], 'edges': []}}
    draft = {'nodes': [known[item] for item in nodes], 'edges': edges}
    graph = await builder.merge(None, None, draft, stored)
    assert [node['id'] for node in graph['nodes']] == expected
