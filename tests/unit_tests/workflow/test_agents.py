"""Agents, tools, settings and failures inside a workflow."""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from langbot.pkg.api.http.service.workflow import (
    WorkflowService,
    hide,
    keep_secrets,
    public_graph,
    secret_settings,
    without_secrets,
)
from langbot.pkg.workflow import agents, structured
from langbot.pkg.workflow.delivery import ChatAnswers
from langbot.pkg.workflow.flow import execute_flow
from langbot.pkg.workflow.graph import settings_value, validate
from langbot.pkg.workflow.memory import RunMemory, expiry
from langbot.pkg.workflow.operations import message_text
from langbot.pkg.workflow.runtime import WorkflowRuntime
from langbot.pkg.workflow.steps import run_step
from langbot.pkg.workflow.values import transform

FIELDS = [
    {'key': 'score', 'type': 'number', 'min': 0, 'max': 100, 'required': True},
    {'key': 'risk', 'type': 'boolean'},
    {'key': 'level', 'type': 'choice', 'options': 'high，low'},
    {'key': 'tags', 'type': 'list'},
    {'key': 'note', 'type': 'text'},
]


@pytest.mark.parametrize(
    'answer',
    [
        '{"score": "85", "risk": "是", "level": "HIGH", "tags": "a", "note": null}',
        'Sure!\n```json\n{"score": 85, "risk": true, "level": "high", "tags": ["a"]}\n```\nDone.',
        'I use {braces} first. {"score": 850, "risk": 1, "level": "high", "tags": ["a"], "extra": 1}',
    ],
)
def test_structured_answers_survive_their_wrapping(answer):
    result = structured.parse(answer, FIELDS)
    assert result['risk'] is True and result['level'] == 'high' and result['tags'] == ['a'] and result['note'] is None
    assert result['score'] in (85, 100) and result['ok'] is True


def test_missing_fields_and_nonsense_are_told_apart():
    assert structured.parse('{"risk": false}', FIELDS)['ok'] is False
    assert structured.parse('{"level": "other", "score": 1}', FIELDS)['level'] is None
    assert structured.parse('{"a": 1}', [{'key': 'a', 'type': 'text'}]) == {'a': '1', 'ok': True}
    with pytest.raises(ValueError):
        structured.parse('no idea', FIELDS)
    text = structured.instructions(FIELDS)
    assert '"level": one of ["high", "low"]' in text and 'at least 0, at most 100' in text


SCHEMA = {
    'properties': {
        'q': {'type': 'string'},
        'n': {'type': 'integer'},
        'on': {'type': 'boolean'},
        'ids': {'type': 'array'},
        'data': {'type': 'object'},
    },
    'required': ['q'],
}


def test_tool_parameters_follow_the_schema():
    raw = {'q': 'x', 'n': '3', 'on': '否', 'ids': 'a\nb', 'data': '{"k": 1}'}
    assert agents.tool_parameters(SCHEMA, raw) == {'q': 'x', 'n': 3, 'on': False, 'ids': ['a', 'b'], 'data': {'k': 1}}
    assert agents.tool_parameters(SCHEMA, {'q': 'x', 'n': '', 'ids': '["c"]'}) == {'q': 'x', 'ids': ['c']}
    for bad in ({}, {'q': ''}, {'q': 'x', 'n': '1.5'}, {'q': 'x', 'on': 'maybe'}, {'q': 'x', 'data': 'no'}):
        with pytest.raises(ValueError):
            agents.tool_parameters(SCHEMA, bad)


def test_tool_answers_become_text_and_data():
    assert agents.tool_output('hi') == {'text': 'hi', 'result': 'hi'}
    assert agents.tool_output({'a': 1}) == {'text': '{"a": 1}', 'result': {'a': 1}}
    parts = [SimpleNamespace(model_dump=lambda mode: {'type': 'text', 'text': '{"n": 2}'})]
    assert agents.tool_output(parts) == {'text': '{"n": 2}', 'result': {'n': 2}}


def context():
    return SimpleNamespace(bot_uuid='bot', workspace_uuid='ws', instance_uuid='i', placement_generation=1)


async def test_a_tool_step_calls_the_chosen_source_and_tests_only_pretend(monkeypatch):
    from langbot.pkg.agent.runner import execution_context

    monkeypatch.setattr(execution_context, 'build_execution_query', lambda *args, **kwargs: SimpleNamespace())
    monkeypatch.setattr(
        agents, '_envelope', lambda *args: SimpleNamespace(event_id='', workspace_id='', conversation_id=None)
    )
    ap = SimpleNamespace(
        tool_mgr=SimpleNamespace(
            get_tool_catalog=AsyncMock(
                return_value=[
                    {'name': 'find', 'source': 'mcp', 'source_id': 'one', 'parameters': SCHEMA},
                    {'name': 'find', 'source': 'plugin', 'source_id': 'a/b', 'parameters': SCHEMA},
                ]
            ),
            execute_func_call=AsyncMock(return_value='ok'),
        )
    )
    runtime = WorkflowRuntime(context())
    config = {'tool': 'find', 'source': 'plugin', 'source_id': 'a/b', 'params': {'q': 'x'}}
    assert await agents.tool('t', config, {'text': ''}, ap, runtime) == {'text': 'ok', 'result': 'ok'}
    call = ap.tool_mgr.execute_func_call.await_args
    assert call.args[:2] == ('find', {'q': 'x'}) and call.kwargs['source_ref'] == {
        'source': 'plugin',
        'source_id': 'a/b',
    }
    runtime.simulate = True
    assert (await agents.tool('t', config, {'text': ''}, ap, runtime))['simulated'] is True
    assert ap.tool_mgr.execute_func_call.await_count == 1
    with pytest.raises(ValueError, match='not available'):
        await agents.tool('t', {**config, 'tool': 'gone'}, {'text': ''}, ap, runtime)


async def test_a_test_run_changes_nothing_outside(monkeypatch):
    from langbot.pkg.workflow import steps

    request = AsyncMock(return_value={'status': 200, 'body': '', 'json': None})
    monkeypatch.setattr(steps, 'request', request)
    shared = dict(ap=None, memory={}, save_memory=None, history=[])
    runtime = SimpleNamespace(simulate=True)
    outputs, _ = await run_step('http', {'method': 'POST', 'url': 'x'}, {}, runtime=runtime, **shared)
    assert outputs['simulated'] is True and not request.await_count
    await run_step('http', {'method': 'GET', 'url': 'x'}, {}, runtime=runtime, **shared)
    assert request.await_count == 1


def node(ident, kind, **config):
    return {'id': ident, 'type': kind, 'name': '', 'config': config}


def line(*nodes, **extra):
    edges = [{'from': a['id'], 'to': b['id']} for a, b in zip(nodes, nodes[1:])]
    return {'nodes': list(nodes), 'edges': edges, **extra}


async def run(graph, message=None, runtime=None, memory=None):
    memory = memory or RunMemory(None, 'ws', 'wf', 'p', 'u', '', test=True)
    runtime = runtime or SimpleNamespace(reply=AsyncMock(return_value=None), simulate=False)
    return await execute_flow(
        graph,
        message or {'text': 'hi'},
        ap=None,
        runtime=runtime,
        memory=memory.values,
        save_memory=memory.write,
        history=[],
        models=set(),
        targets=None,
    )


START = node('start', 'start', type='message')


async def test_any_step_can_fail_without_ending_the_flow(monkeypatch):
    graph = line(
        START,
        node('t', 'transform', mode='number', input='{{ start.text }}', on_error='continue'),
        node('r', 'reply', text='[{{ t.value }}] {{ t.error }}'),
    )
    steps, error = await run(graph)
    assert error is None
    assert steps[-1]['inputs']['text'] == '[] "hi" is not a number'
    graph['nodes'][1]['config']['on_error'] = 'stop'
    graph['nodes'][2]['config']['text'] = 'x'
    steps, error = await run(graph)
    assert 'is not a number' in error and len(steps) == 2


async def test_continue_after_lost_dispatch_preserves_request_for_later_lookup(monkeypatch):
    from langbot.pkg.workflow import access

    runtime = WorkflowRuntime(context())

    async def invoke(ap, runtime, action, payload, *, message):
        if action == 'dispatch_agent':
            runtime.agent_requests[payload['seq']] = 'saved-request'
            raise ConnectionError('lost response')
        assert action == 'agent_receipt'
        assert payload['request_id'] == 'saved-request'
        raise TimeoutError('unavailable')

    monkeypatch.setattr(access, 'invoke', invoke)
    graph = line(
        START,
        node('a', 'call', target_type='agent', target_uuid='saved', deliver='dispatch', on_error='continue'),
        node('b', 'agent_receipt', request_id='{{ a.request_id }}', on_error='continue'),
        node('c', 'transform', mode='number', input='42'),
    )
    steps, error = await run(graph, runtime=runtime)
    assert error is None
    assert steps[1]['outputs'] == {
        'request_id': 'saved-request',
        'run_id': '',
        'status': 'unknown',
        'error': 'lost response',
    }
    assert steps[2]['outputs'] == {'run_id': '', 'status': 'unknown', 'output_artifact_ids': [], 'error': 'unavailable'}
    assert steps[3]['status'] == 'completed'


async def test_reading_steps_are_tried_again(monkeypatch):
    from langbot.pkg.workflow import flow

    calls = []

    async def flaky(kind, config, message, **kwargs):
        if kind == 'code':
            calls.append(1)
            if len(calls) < 3:
                raise ValueError('busy')
            return {'x': 1}, None
        return ({}, None) if kind != 'reply' else ({'sent': True}, None)

    monkeypatch.setattr(flow, 'run_step', flaky)
    monkeypatch.setattr(flow.asyncio, 'sleep', AsyncMock())
    graph = line(START, node('c', 'code', code='x', outputs=['x'], retry=2), node('r', 'reply', text='a', retry=3))
    steps, error = await run(graph)
    assert error is None and len(calls) == 3
    calls.clear()
    graph['nodes'][1]['config']['retry'] = 1
    _, error = await run(graph)
    assert 'busy' in error and len(calls) == 2


def test_settings_have_types_and_are_checked():
    assert settings_value({'type': 'number', 'value': '60'}) == 60
    assert settings_value({'type': 'boolean', 'value': 'true'}) is True
    assert settings_value({'type': 'list', 'value': 'a\n\nb'}) == ['a', 'b']
    graph = line(
        START,
        node('r', 'reply', text='{{ settings.话术 }}'),
        settings=[{'key': '话术', 'type': 'text', 'value': 'Hi'}],
    )
    assert validate(graph) == []
    graph['settings'][0]['key'] = 'other'
    assert [item['code'] for item in validate(graph)] == ['ref_unknown_key']
    graph['settings'] = [{'key': 'a b'}, {'key': 'x'}, {'key': 'x'}]
    assert {'setting_invalid', 'setting_duplicate'} <= {item['code'] for item in validate(graph)}


async def test_steps_read_settings():
    graph = line(
        START,
        node('r', 'reply', text='{{ settings.n }}/{{ settings.on }}'),
        settings=[{'key': 'n', 'type': 'number', 'value': '5'}, {'key': 'on', 'type': 'boolean', 'value': 'true'}],
    )
    steps, error = await run(graph)
    assert error is None and steps[-1]['inputs']['text'] == '5/true'


def test_secret_settings_stay_on_the_server():
    graph = line(START, settings=[{'key': 'k', 'type': 'secret', 'value': 'sk-abc'}, {'key': 'a', 'value': 'x'}])
    shown = public_graph(graph)
    assert shown['settings'][0]['value'] == '***' and shown['settings'][1]['value'] == 'x'
    assert secret_settings(keep_secrets(shown, graph)) == {'k': 'sk-abc'}
    shown['settings'][0]['value'] = 'sk-new'
    assert secret_settings(keep_secrets(shown, graph)) == {'k': 'sk-new'}
    assert without_secrets(graph)['settings'][0]['value'] == ''
    record = hide({'headers': [{'value': 'Bearer sk-abc'}], 'n': 1}, ['sk-abc'])
    assert record == {'headers': [{'value': 'Bearer ***'}], 'n': 1}


def test_recorded_messages_read_as_text():
    chain = [{'type': 'Source', 'id': 1}, {'type': 'Plain', 'text': 'hi '}, {'type': 'Image', 'url': 'x'}]
    assert message_text(json.dumps(chain)) == 'hi [Image]'
    assert message_text('plain') == 'plain'
    assert message_text(json.dumps({'role': 'assistant', 'content': 'ok'})) == 'ok'


def test_expiry_ends_with_the_day_of_the_workflow():
    now = datetime(2026, 11, 29, 23, 30, tzinfo=ZoneInfo('Asia/Shanghai'))
    assert expiry('day', now) == datetime(2026, 11, 29, 16, 0)
    assert expiry(2, now) == datetime(2026, 11, 29, 17, 30)
    assert expiry(None) is None and expiry('never') is None
    with pytest.raises(ValueError):
        expiry('soon', now)


async def test_memory_can_be_forgotten_and_a_test_conversation_goes_on():
    first = RunMemory(None, 'ws', 'wf', 'p', 'u', '', test=True, bot_uuid='b', session_id='person_u')
    await first.write('user', [{'key': 'state', 'value': 'asked'}, {'key': 'n', 'value': 1}])
    await first.write('session', [{'key': 'topic', 'value': 'x'}])
    second = RunMemory(None, 'ws', 'wf', 'p', 'u', '', test=True, session_id='s', initial=first.values)
    assert second.values['user'] == {'state': 'asked', 'n': 1} and second.values['session'] == {'topic': 'x'}
    assert await second.write('user', [{'key': 'n', 'op': 'delete'}]) == {'n': None}
    assert second.values['user'] == {'state': 'asked'}


@pytest.mark.parametrize(
    'kind, text, expected',
    [
        ('phone', '打 138 0013 8000 或 010-12345678', '138 0013 8000'),
        ('email', 'a@b.com, c@d.cn', 'a@b.com'),
        ('url', '看 https://x.y/z?q=1，谢谢', 'https://x.y/z?q=1'),
        ('number', '共 12.5 元', '12.5'),
        ('number', 'Total: 1,234.56 USD', '1,234.56'),
        ('number', '-1,234,567 in all', '-1,234,567'),
        ('number', '1,200, not more', '1,200'),
        ('number', '1234,567', '1234'),
        ('number', '1,2,3', '1'),
        ('url', 'See https://x.y/z.', 'https://x.y/z'),
        ('url', 'Really https://x.y/z?q=1?!', 'https://x.y/z?q=1'),
        ('url', '(docs: https://x.y/z)', 'https://x.y/z'),
        ('url', '[docs](https://x.y/z).', 'https://x.y/z'),
        ('url', 'https://x.y/wiki/A_(b)_c.html', 'https://x.y/wiki/A_(b)_c.html'),
        ('url', '[docs](https://x.y/a(b(c)d)e?a=1).', 'https://x.y/a(b(c)d)e?a=1'),
        ('url', '(see https://x.y/a_(b(c)).)', 'https://x.y/a_(b(c))'),
        ('url', 'https://x.y/a(b(c)d 1', 'https://x.y/a(b(c)d'),
        ('phone', '没有', ''),
    ],
)
def test_finding_needs_no_model(kind, text, expected):
    assert transform({'mode': 'find', 'kind': kind, 'input': text}) == expected


def test_finding_all_and_custom_patterns():
    assert transform({'mode': 'find', 'kind': 'email', 'input': 'a@b.com c@d.cn', 'all': True}) == ['a@b.com', 'c@d.cn']
    links = 'https://a.b/1, https://a.b/2; https://a.b/3.'
    assert transform({'mode': 'find', 'kind': 'url', 'input': links, 'all': True}) == [
        'https://a.b/1',
        'https://a.b/2',
        'https://a.b/3',
    ]
    assert transform({'mode': 'find', 'kind': 'custom', 'pattern': r'\d{6}', 'input': 'no 123456'}) == '123456'
    # What is found can be calculated with.
    found = transform({'mode': 'find', 'kind': 'number', 'input': 'Total: 1,234.56 USD'})
    assert transform({'mode': 'calc', 'input': found, 'by': 2, 'op': 'multiply'}) == 2469.12
    with pytest.raises(ValueError):
        transform({'mode': 'find', 'kind': 'custom', 'pattern': '(', 'input': 'x'})


class Adapter:
    def __init__(self):
        self.sent = []

    async def is_stream_output_supported(self):
        return True

    async def reply_message(self, source, message, quote_origin=False):
        self.sent.append(message)

    async def reply_message_chunk(self, source, bot_message, message, quote_origin=False, is_final=False):
        self.sent.append(message)

    name = 'adapter'


async def test_chat_answers_are_kept_and_sent_only_when_asked():
    adapter = Adapter()
    silent = ChatAnswers(adapter, False)
    await silent.reply_message(None, 'a')
    assert silent.chains == ['a'] and not adapter.sent and not await silent.is_stream_output_supported()
    live = ChatAnswers(adapter, True)
    await live.reply_message_chunk(None, {}, 'par', is_final=False)
    await live.reply_message_chunk(None, {}, 'partial', is_final=True)
    assert live.chains == ['partial'] and adapter.sent == ['par', 'partial']
    assert live.name == 'adapter' and isinstance(live, Adapter)


async def test_messages_of_one_person_run_one_after_another():
    service = WorkflowService(Mock())
    running, most = 0, 0

    async def execute(*args, **kwargs):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1

    service._execute = execute
    same = dict(user_id='u', session_id='person_u', runtime=WorkflowRuntime(context()))
    await asyncio.gather(*(service.execute_workflow(context(), 'wf', **same) for _ in range(3)))
    assert most == 1
    most = 0
    await asyncio.gather(
        *(service.execute_workflow(context(), 'wf', **{**same, 'user_id': str(index)}) for index in range(3))
    )
    assert most == 3
    # A workflow calling itself must not wait for its own turn.
    most, nested = 0, WorkflowRuntime(context())
    nested.depth = 1
    await asyncio.gather(*(service.execute_workflow(context(), 'wf', **{**same, 'runtime': nested}) for _ in range(2)))
    assert most == 2


def test_graphs_with_agents_are_validated():
    agent = {'runner': {'id': 'plugin:a/b/c'}, 'runner_config': {}}
    graph = line(
        START,
        node('a', 'agent', agent=agent, input='{{ start.text }}', fields=[{'key': 'score', 'type': 'number'}]),
        node('r', 'reply', text='{{ a.score }} {{ a.ok }} {{ a.text }}'),
    )
    assert validate(graph) == []
    graph['nodes'][1]['config']['agent'] = {'runner': {'id': ''}, 'runner_config': {}}
    assert [(item['code'], item['field']) for item in validate(graph)] == [('required_missing', 'agent')]
    graph = line(
        START, node('k', 'call', target_type='agent', target_uuid='x'), node('r', 'reply', text='{{ k.text }}')
    )
    assert [item['code'] for item in validate(graph, targets={('agent', 'y')})] == ['target_not_found']
    assert validate(graph, targets={('agent', 'x')}) == []


async def test_calls_stop_before_they_loop_forever():
    runtime = WorkflowRuntime(context(), depth=8, call=AsyncMock())
    with pytest.raises(ValueError, match='levels deep'):
        await run_step(
            'call',
            {'target_type': 'workflow', 'target_uuid': 'x'},
            {'text': 'a'},
            ap=None,
            runtime=runtime,
            memory={},
            save_memory=None,
            history=[],
        )
    assert not runtime.call.await_count


def test_utc_is_used_without_a_workflow_time():
    assert expiry(1).tzinfo is None
    assert abs((expiry(1) - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds() - 3600) < 5
