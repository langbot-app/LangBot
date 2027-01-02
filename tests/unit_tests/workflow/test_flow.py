from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot_plugin.box.models import BoxExecutionResult, BoxExecutionStatus

from langbot.pkg.i18n import language_scope
from langbot.pkg.workflow.graph import render, validate
from langbot.pkg.workflow.flow import execute_flow


def node(kind, **config):
    if kind == 'start':
        config = config or {'type': 'message'}
    return dict(id=kind, name=kind, type=kind, config=config)


def path(*nodes):
    return {'nodes': list(nodes), 'edges': [{'from': a['id'], 'to': b['id']} for a, b in zip(nodes, nodes[1:])]}


@pytest.mark.parametrize(
    ('status', 'exit_code', 'stderr', 'locale', 'expected'),
    [
        (BoxExecutionStatus.TIMED_OUT, None, '', 'en_US', 'Box execution timed out'),
        (BoxExecutionStatus.COMPLETED, 19, '  ', 'en_US', 'Box execution failed with exit code 19'),
        (BoxExecutionStatus.COMPLETED, -9, '', 'zh_Hans', '沙箱执行失败，退出码为 -9'),
        (BoxExecutionStatus.COMPLETED, None, '', 'en_US', 'Box execution failed'),
        (BoxExecutionStatus.TIMED_OUT, None, ' original error\n', 'zh_Hans', 'original error'),
    ],
)
async def test_code_failure_reports_box_outcome_without_echoing_stdout(status, exit_code, stderr, locale, expected):
    result = BoxExecutionResult(
        session_id='test-session',
        backend_name='test',
        status=status,
        exit_code=exit_code,
        stdout='private output',
        stderr=stderr,
        duration_ms=25,
    )
    box = SimpleNamespace(available=True, execute_in_context=AsyncMock(return_value=result))
    with language_scope(locale):
        steps, error = await execute_flow(
            path(node('start'), node('code', code='return {}')),
            {},
            ap=SimpleNamespace(box_service=box),
            runtime=SimpleNamespace(),
            memory={},
            save_memory=None,
            history=[],
            models=set(),
            targets=set(),
        )
    box.execute_in_context.assert_awaited_once()
    assert steps[-1]['error'] == expected
    assert error == f'code: {expected}'


def test_templates():
    assert render(
        ['{{start.x}}/{{memory.y}}/{{missing}}', {'a': '{{start.z}}'}],
        {'start': {'x': False, 'z': '{{memory.y}}'}},
        {'y': [1]},
    ) == ['false/[1]/', {'a': '{{memory.y}}'}]


@pytest.mark.parametrize(
    ('graph', 'code'),
    [
        (path(), 'start_missing'),
        (path(node('start'), node('start')), 'invalid_graph'),
        (
            path(node('start'), node('handoff', target_type='chat', target_uuid='p'), node('reply', text='ok')),
            'handoff_has_next',
        ),
        (path(node('start'), node('classify', categories=[], model_uuid='m')), 'empty_category'),
        (path(node('start'), node('reply', text='{{other.text}}')), 'ref_not_upstream'),
        (path(node('start'), node('reply', text='{{start.other}}')), 'ref_unknown_key'),
        (path(node('start'), node('http')), 'required_missing'),
        (path(node('start'), node('llm', model_uuid='m', prompt='hi')), 'model_not_found'),
        (path(node('start'), node('handoff', target_type='agent', target_uuid='a')), 'target_not_found'),
        ({'nodes': [node('start'), node('reply', text='x')], 'edges': []}, 'unreachable'),
        (
            {
                'nodes': [node('start'), node('reply', text='x')],
                'edges': [{'from': 'start', 'to': 'reply', 'branch': 'else'}],
            },
            'branch_unknown',
        ),
    ],
)
def test_issue_codes(graph, code):
    assert code in {issue['code'] for issue in validate(graph, models=set(), targets=set())}


@pytest.mark.asyncio
async def test_memory_and_branch():
    graph = path(
        node('start'),
        node('remember', items=[{'key': 'last', 'value': '{{start.text}}'}], scope='run'),
        node(
            'condition',
            cases=[dict(id='yes', match='all', rules=[dict(left='{{memory.run.last}}', op='equals', right='hi')])],
        ),
        node('reply', text='{{remember.value.last}}'),
    )
    graph['edges'][-1]['branch'] = 'yes'
    from langbot.pkg.workflow.memory import RunMemory

    store = RunMemory(None, 'workspace', 'workflow', 'qq', 'user', None)
    runtime = SimpleNamespace(reply=AsyncMock(return_value=None))
    steps, error = await execute_flow(
        graph,
        {'text': 'hi'},
        ap=None,
        runtime=runtime,
        memory=store.values,
        save_memory=store.write,
        history=[],
        models=set(),
        targets=set(),
    )
    assert error is None
    assert [step['node_id'] for step in steps] == ['start', 'remember', 'condition', 'reply']
    assert steps[2]['branch'] == 'yes'
    assert steps[-1]['inputs']['text'] == 'hi'
    assert store.values['run'] == {'last': 'hi'}


@pytest.mark.asyncio
async def test_invalid_graph_never_starts():
    steps, error = await execute_flow(
        path(node('start'), node('reply')),
        {},
        ap=None,
        runtime=None,
        memory={},
        save_memory=None,
        history=[],
        models=set(),
        targets=set(),
    )
    assert not steps and 'required_missing' in error


@pytest.mark.asyncio
@pytest.mark.parametrize('answer,branch', [('c1', 'c1'), ('other', 'else')])
async def test_classification(answer, branch):
    from langbot.pkg.workflow.steps import run_step

    model = SimpleNamespace(
        provider=SimpleNamespace(invoke_llm=AsyncMock(return_value=Message(role='assistant', content=answer)))
    )
    app = SimpleNamespace(model_mgr=SimpleNamespace(get_model_by_uuid=AsyncMock(return_value=model)))
    output, selected = await run_step(
        'classify',
        {'model_uuid': 'm', 'categories': [{'id': 'c1', 'label': 'Refund'}]},
        {'text': 'message'},
        ap=app,
        runtime=SimpleNamespace(execution_context=SimpleNamespace(workspace_uuid='w')),
        memory={},
        save_memory=None,
        history=[],
    )
    assert selected == branch
    assert output == {'category': 'Refund' if branch == 'c1' else 'else'}


@pytest.mark.asyncio
@pytest.mark.parametrize('policy', ['stop', 'continue'])
async def test_model_failure(policy):
    app = SimpleNamespace(
        model_mgr=SimpleNamespace(get_model_by_uuid=AsyncMock(side_effect=ValueError('Model unavailable')))
    )
    graph = path(
        node('start'),
        node('llm', model_uuid='m', prompt='hello', on_error=policy),
        node('reply', text='result:{{llm.text}}'),
    )
    runtime = SimpleNamespace(reply=AsyncMock(return_value=None), execution_context=SimpleNamespace(workspace_uuid='w'))
    steps, error = await execute_flow(
        graph,
        {'text': 'hello'},
        ap=app,
        runtime=runtime,
        memory={},
        save_memory=None,
        history=[],
        models={'m'},
        targets=set(),
    )
    if policy == 'stop':
        assert error == 'llm: LLM model with llm_model_uuid m not found'
        runtime.reply.assert_not_awaited()
    else:
        assert error is None
        assert steps[1]['outputs'] == {'text': '', 'error': 'LLM model with llm_model_uuid m not found'}
        assert steps[-1]['inputs']['text'] == 'result:'


@pytest.mark.asyncio
async def test_http_keeps_outbound_policy():
    from langbot.pkg.workflow.steps import request
    from langbot.pkg.utils.outbound_url import UnsafeOutboundUrlError

    with pytest.raises(UnsafeOutboundUrlError):
        await request({'url': 'http://127.0.0.1/'})


@pytest.mark.parametrize('use_images', [True, False])
async def test_llm_passes_images_only_when_enabled(use_images):
    from langbot.pkg.workflow.steps import run_step

    invoke = AsyncMock(return_value=Message(role='assistant', content='done'))
    model = SimpleNamespace(provider=SimpleNamespace(invoke_llm=invoke))
    media = SimpleNamespace(get_media=AsyncMock(return_value=(b'png', 'image/png')))
    app = SimpleNamespace(
        model_mgr=SimpleNamespace(get_model_by_uuid=AsyncMock(return_value=model)),
        storage_mgr=SimpleNamespace(media_cache=media),
    )
    await run_step(
        'llm',
        {'model_uuid': 'm', 'use_images': use_images, 'prompt': 'describe'},
        {'images': ['/api/v1/files/media/cached.png']},
        ap=app,
        runtime=SimpleNamespace(execution_context=SimpleNamespace(workspace_uuid='w')),
        memory={},
        save_memory=None,
        history=[],
    )
    content = invoke.await_args.kwargs['messages'][-1].content
    if use_images:
        assert content[0].text == 'describe'
        assert content[1].image_url.url == 'data:image/png;base64,cG5n'
        media.get_media.assert_awaited_once_with('cached.png')
    else:
        assert content == 'describe'
        media.get_media.assert_not_awaited()


def test_invalid_regex_is_reported_on_save():
    case = {'id': 'c1', 'rules': [{'left': '{{start.text}}', 'op': 'regex', 'right': '(unclosed'}]}
    issues = validate(path(node('start'), node('condition', cases=[case])))
    assert {'code': 'invalid_regex', 'severity': 'error', 'node_id': 'condition', 'field': 'cases.0.rules.0.right'} in (
        issues
    )


async def test_catastrophic_regex_times_out_instead_of_blocking():
    import time

    from langbot.pkg.workflow.steps import run_step

    case = {'id': 'c1', 'rules': [{'left': 'a' * 40 + '!', 'op': 'regex', 'right': '(a|aa)+$'}]}
    started = time.monotonic()
    outputs, branch = await run_step(
        'condition', {'cases': [case]}, {}, ap=None, runtime=None, memory={}, save_memory=None, history=[]
    )
    assert time.monotonic() - started < 2
    assert branch == 'else'
    assert 'timed out' in outputs['error']


def test_user_and_group_memory_are_platform_scoped():
    from langbot.pkg.workflow.memory import RunMemory

    qq = RunMemory(None, 'workspace', 'workflow', 'qq', '123', '456')
    telegram = RunMemory(None, 'workspace', 'workflow', 'telegram', '123', None)
    assert qq.ids['user'] == 'qq:123' != telegram.ids['user']
    assert qq.ids['group'] == 'qq:456'
    assert telegram.ids['group'] is None


@pytest.mark.parametrize('policy', ['continue', 'stop'])
async def test_http_non_2xx_keeps_status(monkeypatch, policy):
    from langbot.pkg.workflow import steps as workflow_steps

    async def not_found(config):
        return {'status': 404, 'body': 'missing', 'json': None, 'error': 'HTTP 404 Not Found'}

    monkeypatch.setattr(workflow_steps, 'request', not_found)
    graph = path(
        node('start'),
        node('http', url='https://example.com/x', on_error=policy),
        node('reply', text='{{http.status}}'),
    )
    runtime = SimpleNamespace(reply=AsyncMock(return_value=None))
    steps, error = await execute_flow(
        graph,
        {'text': 'hi'},
        ap=None,
        runtime=runtime,
        memory={},
        save_memory=None,
        history=[],
        models=None,
        targets=None,
    )
    assert steps[1]['outputs']['status'] == 404
    if policy == 'continue':
        assert error is None
        assert steps[-1]['inputs']['text'] == '404'
    else:
        assert error == 'http: HTTP 404 Not Found'
        assert len(steps) == 2


def start(ident, **config):
    return {'id': ident, 'name': ident, 'type': 'start', 'config': config}


def step(ident, kind='reply', **config):
    return {'id': ident, 'name': ident, 'type': kind, 'config': config or {'text': ident}}


def two_flows():
    """A message flow and a join flow that end in one shared reply."""
    return {
        'nodes': [
            start('msg', type='message'),
            start('join', type='event', events=['group.member_joined']),
            step('draw', 'random', mode='pick', items=['hello']),
            step('shared', text='{{ trigger.sender_name }}|{{ draw.value }}|{{ msg.text }}'),
        ],
        'edges': [
            {'from': 'msg', 'to': 'draw'},
            {'from': 'draw', 'to': 'shared'},
            {'from': 'join', 'to': 'shared'},
        ],
    }


async def run_flow(graph, ident, message):
    runtime = SimpleNamespace(reply=AsyncMock(return_value=None))
    return await execute_flow(
        graph,
        message,
        ap=None,
        runtime=runtime,
        memory={},
        save_memory=None,
        history=[],
        models=set(),
        targets=set(),
        start=ident,
    )


async def test_each_start_runs_its_own_flow_into_shared_steps():
    issues = validate(two_flows())
    assert {issue['code'] for issue in issues} == {'ref_maybe_empty'}
    assert all(issue['severity'] == 'warning' for issue in issues)
    steps, error = await run_flow(two_flows(), 'msg', {'sender_name': 'Ann', 'text': 'hi'})
    assert error is None
    assert [item['node_id'] for item in steps] == ['msg', 'draw', 'shared']
    assert steps[-1]['inputs']['text'] == 'Ann|hello|hi'
    steps, error = await run_flow(two_flows(), 'join', {'sender_name': 'Bob'})
    assert error is None
    assert [item['node_id'] for item in steps] == ['join', 'shared']
    assert steps[-1]['inputs']['text'] == 'Bob||'


async def test_problems_in_another_flow_do_not_block_a_run():
    graph = two_flows()
    graph['nodes'][2]['config'] = {}
    steps, error = await run_flow(graph, 'join', {})
    assert error is None and len(steps) == 2
    steps, error = await run_flow(graph, 'msg', {})
    assert not steps and 'required_missing' in error


def test_cycles_fan_out_and_repeated_starts_are_rejected():
    graph = two_flows()
    graph['edges'].append({'from': 'shared', 'to': 'draw'})
    assert 'cycle' in {issue['code'] for issue in validate(graph)}
    graph = two_flows()
    graph['edges'].append({'from': 'msg', 'to': 'shared'})
    assert 'invalid_graph' in {issue['code'] for issue in validate(graph)}
    graph = two_flows()
    graph['nodes'].append(start('again', type='message'))
    assert {'code': 'duplicate_start', 'severity': 'error', 'node_id': 'again'} in validate(graph)


def test_floating_drafts_only_warn():
    graph = two_flows()
    graph['nodes'].append(step('draft', 'http'))
    graph['nodes'][-1]['config'] = {'url': ''}
    entries = [issue for issue in validate(graph) if issue.get('node_id') == 'draft']
    assert entries and all(issue['severity'] == 'warning' for issue in entries)


def test_branches_may_merge_and_variables_of_one_branch_may_be_empty():
    graph = {
        'nodes': [
            start('msg', type='message'),
            step('cond', 'condition', cases=[{'id': 'a', 'rules': [{'left': '1', 'op': 'equals', 'right': '1'}]}]),
            step('draw', 'random', mode='pick', items=['x']),
            step('end', text='{{ draw.value }}{{ msg.text }}'),
        ],
        'edges': [
            {'from': 'msg', 'to': 'cond'},
            {'from': 'cond', 'branch': 'a', 'to': 'draw'},
            {'from': 'cond', 'branch': 'else', 'to': 'end'},
            {'from': 'draw', 'to': 'end'},
        ],
    }
    assert [(issue['code'], issue['severity']) for issue in validate(graph)] == [('ref_maybe_empty', 'warning')]


@pytest.mark.parametrize(
    'config,answer,expected,level,removes',
    [
        ({}, '<think>a</think>b', '<think>a</think>b', None, False),
        ({'reasoning': 'provider_default'}, 'b', 'b', 'provider_default', False),
        ({'remove_think': True, 'reasoning': 'high'}, '<think>a</think>\nb', 'b', 'high', True),
    ],
)
async def test_llm_thinking_options(monkeypatch, config, answer, expected, level, removes):
    from langbot.pkg.workflow import steps

    seen = {}

    async def invoke(ap, runtime, action, payload):
        seen.update(payload)
        return {'message': {'role': 'assistant', 'content': answer}}

    monkeypatch.setattr(steps.access, 'invoke', invoke)
    output, _ = await steps.run_step(
        'llm',
        {'model_uuid': 'm', 'prompt': 'p', **config},
        {},
        ap=None,
        runtime=None,
        memory={},
        save_memory=None,
        history=[],
    )
    assert output == {'text': expected}
    assert (seen['reasoning_level'], seen['remove_think']) == (level, removes)


def test_unknown_thinking_level_is_reported():
    from langbot.pkg.provider.modelmgr import reasoning
    from langbot.pkg.workflow.graph import REASONING_LEVELS, validate

    graph = {
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {}},
            {'id': 'm', 'type': 'llm', 'config': {'model_uuid': 'x', 'prompt': 'p', 'reasoning': 'a lot'}},
        ],
        'edges': [{'from': 'start', 'to': 'm'}],
    }
    assert any('reasoning' in str(item) for item in validate(graph))
    assert REASONING_LEVELS == reasoning.REASONING_LEVELS
