"""Every event comes with its own actions, and workflows can use all of them."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner.interaction_manager import InteractionManager
from langbot.pkg.agent.runner.interaction_store import InteractionStore
from langbot.pkg.agent.runner.platform_tools import PLATFORM_TOOL_DEFINITIONS
from langbot.pkg.api.application import capabilities
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.workflow import operations
from langbot.pkg.workflow.flow import execute_flow
from langbot.pkg.workflow.graph import validate
from langbot.pkg.workflow.interaction import form_fields
from langbot.pkg.workflow.runtime import WorkflowRuntime
from langbot.pkg.workflow.steps import run_step

from tests.unit_tests.agent.test_interaction_manager import Adapter

CONTEXT = ExecutionContext(instance_uuid='i', workspace_uuid='w', placement_generation=1, bot_uuid='b')
GROUP_MESSAGE = {
    'event_type': 'message.received',
    'data': {},
    'actor': {'actor_type': 'user', 'actor_id': 'user-1'},
    'delivery': {
        'surface': 'platform',
        'reply_target': {'target_type': 'group', 'target_id': 'g1', 'group_id': 'g1', 'message_id': 'm1'},
    },
}
CHOICES = {'text': 'Which one?', 'options': [{'id': 'a', 'label': 'Buy'}, {'id': 'b', 'label': 'Return'}]}


def node(ident, kind, **config):
    return {'id': ident, 'type': kind, 'name': ident, 'config': config}


def runtime_for(context, **values):
    runtime = WorkflowRuntime(CONTEXT, workflow_uuid='wf', run_id='run', **values)
    runtime.platform_session = operations.platform_session(bot_uuid='b', context=context)
    return runtime


async def step(kind, config, ap, runtime):
    return await run_step(
        kind, config, {'text': 'hi'}, ap=ap, runtime=runtime, memory={}, save_memory=None, history=[], step_id='ask'
    )


def test_every_event_action_has_a_step():
    event_actions = {tool.name for tool in PLATFORM_TOOL_DEFINITIONS if tool.scope == 'event'}
    own_steps = {'event_reply': 'reply', 'request_interaction': 'ask'}
    assert set(own_steps) == event_actions & operations.STEP_ONLY_TOOLS


@pytest.mark.parametrize(
    'context,action,error',
    [
        ({**GROUP_MESSAGE, 'event_type': 'friend.added'}, 'event_kick_member', 'does not offer'),
        (
            {**GROUP_MESSAGE, 'delivery': {'reply_target': {'target_type': 'person', 'target_id': 'u'}}},
            'event_mute_member',
            'no group member',
        ),
        ({'event_type': 'friend.request_received', 'data': {}}, 'event_respond_friend_request', 'no request'),
        ({}, 'event_get_actor', 'needs the event'),
    ],
)
async def test_event_actions_only_run_on_events_that_offer_them(context, action, error):
    adapter = SimpleNamespace(get_supported_apis=lambda: ['mute_member', 'kick_member', 'approve_friend_request'])
    ap = SimpleNamespace(
        platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter))),
        telemetry=None,
    )
    config = {'action': action, 'params': {'approve': 'true'}}
    with pytest.raises(ValueError, match=error):
        await operations.platform(config, ap, runtime_for(context), capabilities.call_platform_api)


def test_a_flow_whose_event_never_offers_the_action_is_rejected():
    def issues(trigger, action):
        graph = {
            'nodes': [node('start', 'start', **trigger), node('p', 'platform', action=action, params={})],
            'edges': [{'from': 'start', 'to': 'p'}],
        }
        return [item['code'] for item in validate(graph)]

    request = {'type': 'event', 'events': ['friend.request_received']}
    assert issues(request, 'event_respond_friend_request') == []
    assert issues({'type': 'event', 'events': ['friend.*']}, 'event_respond_friend_request') == []
    assert issues({'type': 'event', 'events': ['*']}, 'event_respond_friend_request') == []
    assert issues({'type': 'message'}, 'event_respond_friend_request') == ['event_action_mismatch']
    assert issues({'type': 'schedule'}, 'event_get_actor')[-1] == 'event_action_mismatch'
    assert issues({'type': 'message'}, 'platform_get_user_info') == []


@pytest.fixture
async def asking(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "i.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ap = SimpleNamespace(persistence_mgr=SimpleNamespace(get_db_engine=lambda: engine), logger=None)
    manager = InteractionManager(ap, InteractionStore(engine))
    ap.agent_run_orchestrator = SimpleNamespace(interaction_manager=manager)

    def use(adapter):
        ap.platform_mgr = SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter)))
        return ap, manager

    yield use
    await engine.dispose()


async def press(manager, adapter, actor='user-1', **submission):
    record = await manager.consume_callback(
        callback_token=adapter.token,
        submission={'values': {}, **submission},
        bot_id='b',
        conversation_id='group_g1',
        actor_id=actor,
    )
    assert manager.wake_waiter(record, actor)


async def test_buttons_choose_the_branch(asking):
    adapter = Adapter()
    ap, manager = asking(adapter)
    paused = []
    runtime = runtime_for(GROUP_MESSAGE)

    class Pause:
        async def __aenter__(self):
            paused.append('waiting')

        async def __aexit__(self, *args):
            paused.append('back')

    runtime.pause = Pause
    task = asyncio.create_task(step('ask', CHOICES, ap, runtime))
    await adapter.sent.wait()
    assert paused == ['waiting']
    with pytest.raises(Exception):
        await press(manager, adapter, actor='someone-else', action_id='b')
    await press(manager, adapter, action_id='b')
    assert await task == ({'answer': 'Return', 'answered': True}, 'b')
    assert paused == ['waiting', 'back']
    assert str(runtime.replies[0]) == 'Which one?\n[Buy / Return]'


async def test_platforms_without_buttons_take_the_number_or_the_words(asking):
    for answer in ('2', 'return'):
        adapter = Adapter(native=False)
        ap, manager = asking(adapter)
        task = asyncio.create_task(step('ask', CHOICES, ap, runtime_for(GROUP_MESSAGE)))
        await adapter.sent.wait()
        where = dict(workspace_id='w', bot_id='b', conversation_id='group_g1', actor_id='user-1')
        assert not await manager.consume_text_message(**where, text='something else')
        assert await manager.consume_text_message(**where, text=answer)
        assert (await task)[1] == 'b'


async def test_forms_fall_back_to_one_question_after_another(asking):
    adapter = Adapter(native=False)
    ap, manager = asking(adapter)
    config = {
        'text': 'Your details',
        'mode': 'form',
        'options': [{'id': 'submitted', 'label': 'Done'}],
        'fields': [{'key': 'name'}, {'key': 'size', 'type': 'choice', 'options': 'S, M'}],
    }
    task = asyncio.create_task(step('ask', config, ap, runtime_for(GROUP_MESSAGE)))
    where = dict(workspace_id='w', bot_id='b', conversation_id='group_g1', actor_id='user-1')
    for count, answer in enumerate(('Ada', '2'), 1):
        while len(adapter.messages) < count or not manager._text_waiters:
            await asyncio.sleep(0.01)
        assert await manager.consume_text_message(**where, text=answer)
        while manager._text_waiters and not task.done() and len(adapter.messages) == count:
            await asyncio.sleep(0.01)
    assert await task == ({'answer': '', 'answered': True, 'name': 'Ada', 'size': 'M'}, 'submitted')


async def test_no_answer_takes_the_other_branch(asking, monkeypatch):
    ap, manager = asking(Adapter())
    monkeypatch.setattr(manager, 'request_interaction', AsyncMock(return_value={'status': 'timeout'}))
    result = await step('ask', {**CHOICES, 'timeout': '5'}, ap, runtime_for(GROUP_MESSAGE))
    assert result == ({'answer': '', 'answered': False}, 'else')
    call = manager.request_interaction.await_args.kwargs
    assert call['timeout'] == 300 and call['responders'] == 'actor'


async def test_test_runs_take_the_first_choice_and_ask_nobody():
    context = {
        **GROUP_MESSAGE,
        'delivery': {**GROUP_MESSAGE['delivery'], 'platform_capabilities': {'debug_mock': True}},
    }
    assert (await step('ask', CHOICES, None, runtime_for(context)))[1] == 'a'
    with pytest.raises(ValueError, match='nobody to ask'):
        await step('ask', CHOICES, None, runtime_for({}))


async def test_waiting_does_not_use_up_the_time_of_the_run(monkeypatch):
    from langbot.pkg.workflow import flow, steps

    monkeypatch.setattr(flow, 'RUN_SECONDS', 0.2)
    real = steps.run_step

    async def slow(kind, *args, **kwargs):
        if kind == 'ask':
            await asyncio.sleep(0.4)
            return {'answer': 'Buy', 'answered': True}, 'a'
        if kind in ('start', 'reply'):
            await asyncio.sleep(0.14)
        return await real(kind, *args, **kwargs)

    monkeypatch.setattr(flow, 'run_step', slow)
    graph = {
        'nodes': [node('start', 'start', type='message'), node('q', 'ask', **CHOICES), node('r', 'reply', text='x')],
        'edges': [{'from': 'start', 'to': 'q'}, {'from': 'q', 'to': 'r', 'branch': 'a'}],
    }
    assert validate(graph) == []
    steps_run, error = await execute_flow(
        graph,
        {'text': 'hi'},
        ap=None,
        runtime=runtime_for(GROUP_MESSAGE),
        memory={},
        save_memory=None,
        history=[],
        models=None,
        targets=None,
    )
    assert [item['node_id'] for item in steps_run] == ['start', 'q', 'r']
    # Later steps are limited again.
    assert 'timed out' in error


def test_form_fields_use_native_types():
    assert form_fields(
        [{'key': 'a', 'type': 'choice', 'options': 'x\ny', 'description': 'Pick', 'required': True}]
    ) == [
        {
            'id': 'a',
            'label': 'Pick',
            'type': 'select',
            'required': True,
            'options': [{'value': 'x', 'label': 'x'}, {'value': 'y', 'label': 'y'}],
        }
    ]
