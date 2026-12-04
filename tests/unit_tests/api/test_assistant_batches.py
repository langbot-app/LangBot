"""What is confirmed is exactly what runs, and every call in the history has its result."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from langbot_plugin.api.entities.builtin.provider.message import Message

from langbot.pkg.api.http.service import assistant as module
from tests.unit_tests.api.test_management_assistant import assistant, context  # noqa: F401


def calls(*items, content=''):
    return Message.model_validate(
        {
            'role': 'assistant',
            'content': content,
            'tool_calls': [
                {'id': f'c{index}', 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(arguments)}}
                for index, (name, arguments) in enumerate(items)
            ],
        }
    )


def create(name):
    return 'workspace_call', {'operation_id': 'pipeline.create', 'arguments': {'pipeline_data': {'name': name}}}


def results(conversation):
    return {m['tool_call_id']: json.loads(m['content']) for m in conversation['messages'] if m['role'] == 'tool'}


def assert_every_call_is_answered(messages):
    open_calls = set()
    for message in messages:
        if message['role'] == 'tool':
            open_calls.discard(message['tool_call_id'])
        else:
            assert not open_calls
            open_calls = {call['id'] for call in message.get('tool_calls') or []}
    assert not open_calls


async def test_a_batch_with_a_broken_call_is_not_half_confirmed(assistant):  # noqa: F811
    service, ap, provider = assistant
    provider.invoke_llm.side_effect = [
        calls(create('Good'), ('workspace_call', {'operation_id': 'pipeline.create', 'arguments': {'nope': 1}})),
        calls(create('Good')),
        Message(role='assistant', content='Done'),
    ]
    c = context()
    created = await service.create(c)
    turn = await service.turn(c, created['uuid'], 0, 'go')
    # The good half was proposed again, so this confirmation is not empty.
    assert turn['status'] == 'approval' and len(service.public_view(turn)['pending']) == 1
    ap.pipeline_service.create_pipeline.assert_not_awaited()
    done = await service.turn(c, created['uuid'], turn['revision'], approved=True)
    assert done['status'] == 'ready'
    ap.pipeline_service.create_pipeline.assert_awaited_once()
    assert_every_call_is_answered(done['messages'])


async def test_continuing_after_a_failed_write_keeps_the_history_valid(assistant):  # noqa: F811
    service, ap, provider = assistant
    ap.pipeline_service.create_pipeline = AsyncMock(side_effect=RuntimeError('boom'))
    provider.invoke_llm.side_effect = [
        calls(create('A'), create('B')),
        Message(role='assistant', content='It failed'),
    ]
    c = context()
    created = await service.create(c)
    turn = await service.turn(c, created['uuid'], 0, 'go')
    failed = await service.turn(c, created['uuid'], turn['revision'], approved=True)
    assert failed['error'] == 'tool_failed'
    assert 'Not executed' in results(failed)['c1']['error']
    resumed = await service.turn(c, created['uuid'], failed['revision'], continue_run=True)
    assert resumed['status'] == 'ready'
    assert_every_call_is_answered(resumed['messages'])
    sent = provider.invoke_llm.await_args.kwargs['messages']
    assert_every_call_is_answered([m.model_dump(mode='json') for m in sent])


def test_calls_left_open_by_a_crash_are_answered_where_they_belong():
    conversation = {
        'messages': [
            calls(('a', {}), ('b', {})).model_dump(mode='json'),
            Message(role='tool', content='{}', tool_call_id='c0').model_dump(mode='json'),
            Message(role='user', content='hello').model_dump(mode='json'),
            calls(('a', {})).model_dump(mode='json'),
        ]
    }
    module.AssistantService._close_calls(conversation)
    assert [m['role'] for m in conversation['messages']] == ['assistant', 'tool', 'tool', 'user', 'assistant', 'tool']
    assert_every_call_is_answered(conversation['messages'])


async def test_a_run_stops_after_its_rounds_and_can_go_on(assistant, monkeypatch):  # noqa: F811
    service, ap, provider = assistant
    monkeypatch.setattr(module, 'MAX_ROUNDS', 3)
    ap.pipeline_service.get_pipelines = AsyncMock(return_value=[])
    ap.knowledge_service = SimpleNamespace(
        get_knowledge_bases=AsyncMock(return_value=[]), list_knowledge_engines=AsyncMock(return_value=[])
    )
    ap.llm_model_service = SimpleNamespace(get_llm_models=AsyncMock(return_value=[]))
    ap.embedding_models_service = SimpleNamespace(get_embedding_models=AsyncMock(return_value=[]))
    operations = ['pipeline.list', 'knowledge.base.list', 'knowledge.engine.list']
    provider.invoke_llm.side_effect = [
        *(calls(('workspace_call', {'operation_id': operation, 'arguments': {}})) for operation in operations),
        Message(role='assistant', content='Done'),
    ]
    c = context()
    created = await service.create(c)
    paused = await service.turn(c, created['uuid'], 0, 'go')
    assert (paused['status'], paused['error']) == ('paused', 'round_limit')
    done = await service.turn(c, created['uuid'], paused['revision'], continue_run=True)
    assert done['status'] == 'ready'


async def test_one_workspace_cannot_take_every_run(assistant, monkeypatch):  # noqa: F811
    import pytest

    service, _, _ = assistant
    service._runs = {str(i): {'workspace': 'workspace-a'} for i in range(module.MAX_WORKSPACE_RUNS)}
    body = SimpleNamespace(revision=0)
    with pytest.raises(module.AssistantError, match='busy'):
        service.start_run(context(), 'new', body)
