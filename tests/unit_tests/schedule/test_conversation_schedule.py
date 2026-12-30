"""Scheduled tasks that act in a bot conversation (``conversation`` action, LANG-781)."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider import message as provider_message

from langbot.pkg.agent.runner import transcript_store
from langbot.pkg.agent.runner.platform_tools import execute_platform_tool
from langbot.pkg.agent.runner.result_normalizer import AgentResultNormalizer
from langbot.pkg.agent.schedule_event import build_schedule_event
from langbot.pkg.agent.schedule_executor import AgentScheduledExecutor
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.platform.botmgr import RuntimeBot
from langbot.pkg.platform.schedule_conversation import ConversationScheduledExecutor
from langbot.pkg.platform.schedule_executor import BotMessageScheduledExecutor
from langbot.pkg.schedule.schemas import validate_action_spec
from langbot.pkg.schedule.spi import ErrorBucket, ScheduledExecutionContext

AGENT = {
    'uuid': 'agent-1',
    'kind': 'agent',
    'name': 'Helper',
    'config': {'runner': {'id': 'runner-1'}, 'runner_config': {'runner-1': {}}},
}


def route(target_type, target_uuid='p-1', **extra):
    return {
        'id': 'route-1',
        'event_pattern': 'message.received',
        'target_type': target_type,
        'target_uuid': target_uuid,
        'enabled': True,
        'priority': 0,
        'order': 0,
        **extra,
    }


class FakeRuntimeBot:
    def __init__(self, bindings):
        self.bot_entity = SimpleNamespace(uuid='bot-1', event_bindings=bindings)
        self.adapter = SimpleNamespace(get_supported_apis=lambda: ['send_message'])

    def diagnose_eba_event_binding(self, event, event_type):
        return RuntimeBot._evaluate_eba_event_bindings(self.bot_entity.event_bindings, event, event_type)


class FakePolicy:
    def __init__(self, banned=(), blocked=False):
        self.banned = set(banned)
        self.blocked = blocked
        self.prepared = []

    def check_access(self, launcher_type, launcher_id, sender_id):
        return SimpleNamespace(allowed=f'{launcher_type}_{launcher_id}' not in self.banned)

    def attach(self, query, config=None):
        query._message_policy = self

    async def prepare_reply_chain(self, query, chain):
        self.prepared.append((query, str(chain)))
        if self.blocked:
            return None
        return chain


class FakePolicyManager:
    def __init__(self, policy):
        self.policy = policy
        self.calls = []

    async def get_runtime(self, context, bot_uuid, *, route_id=None, pipeline_uuid=None):
        self.calls.append((bot_uuid, route_id, pipeline_uuid))
        return self.policy


def make_ap(*, bindings, answer='Good morning!', policy=None, bot_enabled=True, agent=AGENT, results=None):
    sent, monitoring, runs = [], [], []
    runtime_bot = FakeRuntimeBot(bindings)

    async def run(event, binding, bound_plugins=None, adapter_context=None):
        runs.append((event, binding, adapter_context))
        await adapter_context['_result_observer']({'type': 'run.started', 'run_id': 'agent-run-1'})
        for item in results if results is not None else [provider_message.Message(role='assistant', content=answer)]:
            yield item

    async def get_bot(context, bot_uuid, include_secret=False):
        return {'uuid': 'bot-1', 'name': 'Bot', 'enable': bot_enabled} if bot_uuid == 'bot-1' else None

    async def send_message(context, bot_uuid, target_type, target_id, chain):
        sent.append((bot_uuid, target_type, target_id, chain))

    async def record_message(context, **kwargs):
        monitoring.append(kwargs)
        return 'monitoring-1'

    async def get_agent(context, uuid):
        return agent if agent and uuid == agent['uuid'] else None

    async def get_pipeline(context, uuid, include_secret=False):
        return {'uuid': uuid, 'name': 'Chat', 'config': {}} if uuid == 'p-1' else None

    async def get_execution_binding(workspace_uuid):
        return SimpleNamespace(instance_uuid='local', placement_generation=1)

    ap = SimpleNamespace(
        bot_service=SimpleNamespace(get_bot=get_bot, send_message=send_message),
        platform_mgr=SimpleNamespace(find_runtime_bot=lambda context, uuid: runtime_bot if uuid == 'bot-1' else None),
        monitoring_service=SimpleNamespace(record_message=record_message),
        agent_service=SimpleNamespace(get_agent=get_agent),
        pipeline_service=SimpleNamespace(get_pipeline=get_pipeline),
        workspace_service=SimpleNamespace(get_execution_binding=get_execution_binding),
        agent_run_orchestrator=SimpleNamespace(run=run),
        message_policy_mgr=FakePolicyManager(policy or FakePolicy()),
        persistence_mgr=SimpleNamespace(get_db_engine=lambda: None),
    )
    ap.sent, ap.monitoring, ap.runs = sent, monitoring, runs
    return ap


@pytest.fixture
def transcripts(monkeypatch):
    rows = []

    def init(self, engine):
        self.engine = engine

    async def append(self, **kwargs):
        rows.append(kwargs)
        return 'transcript-1'

    monkeypatch.setattr(transcript_store.TranscriptStore, '__init__', init)
    monkeypatch.setattr(transcript_store.TranscriptStore, 'append_transcript', append)
    return rows


@pytest.fixture
def pipeline_query(monkeypatch):
    from langbot.pkg.agent.runner import pipeline_entry

    calls = []

    async def build(ap, context, event, pipeline_uuid, pipeline):
        calls.append((context, event, pipeline_uuid))
        return SimpleNamespace(query_id=7), SimpleNamespace(runner_id='runner-1', processor_type='pipeline'), None

    monkeypatch.setattr(pipeline_entry, 'build_pipeline_query', build)
    return calls


def action(**extra):
    return {
        'type': 'conversation',
        'bot_uuid': 'bot-1',
        'target': {'target_type': 'group', 'target_id': 'g1'},
        'instruction': 'Wish everyone good morning',
        **extra,
    }


def context(spec, **extra):
    return ScheduledExecutionContext(
        workspace_uuid='ws-1',
        task_uuid='task-1',
        run_uuid='run-1',
        occurrence_key='occ',
        trigger_source='schedule',
        scheduled_for=dt.datetime(2026, 12, 1, 23, 0),
        action_type=spec['type'],
        action_spec=spec,
        task_name='Morning',
        timezone='Asia/Shanghai',
        **extra,
    )


# ------------------------------------------------------------------- event


def test_schedule_event_is_a_system_event_in_the_conversation():
    event = build_schedule_event(
        workspace_uuid='ws-1',
        task_uuid='task-1',
        run_uuid='run-1',
        task_name='Morning',
        trigger_source='schedule',
        scheduled_for=dt.datetime(2026, 12, 1, 23, 0),
        timezone_name='Asia/Shanghai',
        instruction='Wish everyone good morning',
        bot_uuid='bot-1',
        target_type='group',
        target_id='g1',
        now=dt.datetime(2026, 12, 1, 23, 0, 30, tzinfo=dt.timezone.utc),
    )
    assert event.event_type == 'schedule.triggered' and event.source == 'scheduler'
    assert event.conversation_id == 'group_g1' and event.bot_id == 'bot-1'
    assert event.actor.actor_type == 'system'
    # No user text is fabricated.
    assert event.input.text is None and event.input.contents == []
    assert event.delivery.reply_target == {'target_type': 'group', 'target_id': 'g1'}
    data = event.data
    assert data['schedule'] == {
        'task_uuid': 'task-1',
        'run_uuid': 'run-1',
        'name': 'Morning',
        'source': 'schedule',
        'origin_task_uuid': 'task-1',
        'trigger_depth': 0,
    }
    assert data['trigger']['scheduled_for'] == '2026-12-02T07:00:00+08:00'
    assert data['trigger']['late_seconds'] == 30
    assert data['trigger']['description'] == '2026-12-02 07:00 (Wednesday, Asia/Shanghai)'
    assert data['now'] == {'local': '2026-12-02T07:00:30+08:00', 'timezone': 'Asia/Shanghai', 'weekday': 'Wednesday'}
    assert data['instruction'] == 'Wish everyone good morning'
    assert data['instruction_author'] == 'member' and data['allow_skip'] is True


def test_conversation_spec_validation():
    spec = validate_action_spec(action())
    assert spec.processor.mode == 'route'
    assert validate_action_spec(action(processor={'mode': 'agent', 'agent_uuid': 'a'})).processor.agent_uuid == 'a'
    with pytest.raises(ValueError):
        validate_action_spec(action(target={'target_type': 'channel', 'target_id': 'x'}))
    with pytest.raises(ValueError):
        validate_action_spec(action(processor={'mode': 'agent'}))


# ------------------------------------------------------------------ routing


@pytest.mark.asyncio
async def test_route_to_agent_runs_agent_and_delivers(transcripts):
    ap = make_ap(bindings=[route('agent', 'agent-1')])
    result = await ConversationScheduledExecutor(ap).execute(context(action()))

    assert result.status == 'completed', result
    assert result.agent_run_id == 'agent-run-1'
    event, binding, adapter_context = ap.runs[0]
    assert binding.processor_id == 'agent-1' and binding.delivery_policy.enable_reply is False
    assert isinstance(adapter_context['_execution_context'], ExecutionContext)
    assert adapter_context['_host_writes_transcript'] is True
    assert event.conversation_id == 'group_g1'
    assert ap.sent == [('bot-1', 'group', 'g1', [{'type': 'Plain', 'text': 'Good morning!'}])]
    # Outbound policy of the matched route ran.
    assert ap.message_policy_mgr.policy.prepared
    # Both the initial route lookup and outbound delivery need the selected policy.
    assert ap.message_policy_mgr.calls[0] == ap.message_policy_mgr.calls[-1] == ('bot-1', 'route-1', None)
    assert event.delivery.platform_capabilities.get('supported_apis') == ['send_message']
    # Monitoring and transcript use the same conversation id real chats use.
    assert ap.monitoring[0]['session_id'] == 'group_g1'
    assert ap.monitoring[0]['pipeline_id'] == 'agent-1' and ap.monitoring[0]['handled_by'] == 'scheduler'
    assert transcripts[0]['conversation_id'] == 'group_g1'
    assert transcripts[0]['role'] == 'assistant' and transcripts[0]['content'] == 'Good morning!'
    assert transcripts[0]['bot_id'] == 'bot-1'
    assert transcripts[0]['metadata'] == {'source': 'scheduler', 'schedule_run_uuid': 'run-1'}


@pytest.mark.asyncio
async def test_route_to_chat_uses_system_event_entry(transcripts, pipeline_query):
    ap = make_ap(bindings=[route('pipeline', 'p-1')])
    result = await ConversationScheduledExecutor(ap).execute(context(action()))

    assert result.status == 'completed', result
    pipeline_context, event, pipeline_uuid = pipeline_query[0]
    assert pipeline_uuid == 'p-1' and pipeline_context.pipeline_uuid == 'p-1'
    assert event.event_type == 'schedule.triggered'
    _, binding, adapter_context = ap.runs[0]
    assert binding.processor_type == 'pipeline'
    assert adapter_context['_query'].query_id == 7
    assert ap.message_policy_mgr.calls[0] == ('bot-1', 'route-1', 'p-1')
    assert ap.sent and ap.monitoring[0]['pipeline_name'] == 'Chat'
    assert transcripts and transcripts[0]['conversation_id'] == 'group_g1'


@pytest.mark.asyncio
async def test_route_to_workflow_is_unsupported(transcripts):
    ap = make_ap(bindings=[route('workflow', 'wf-1')])
    result = await ConversationScheduledExecutor(ap).execute(context(action()))
    assert result.status == 'skipped' and result.status_reason == 'route_processor_unsupported'
    assert not ap.runs and not ap.sent


@pytest.mark.parametrize('bindings', [[], [route('discard', '')]])
@pytest.mark.asyncio
async def test_discarded_or_missing_route_skips(bindings, transcripts):
    ap = make_ap(bindings=bindings)
    result = await ConversationScheduledExecutor(ap).execute(context(action()))
    assert result.status == 'skipped' and result.status_reason == 'no_route'
    assert not ap.runs


@pytest.mark.asyncio
async def test_route_filters_see_the_target_conversation(transcripts):
    ap = make_ap(
        bindings=[
            route(
                'agent',
                'agent-1',
                filters=[{'field': 'chat_type', 'operator': 'eq', 'value': 'person'}],
            )
        ]
    )
    result = await ConversationScheduledExecutor(ap).execute(context(action()))
    assert result.status_reason == 'no_route'
    result = await ConversationScheduledExecutor(ap).execute(
        context(action(target={'target_type': 'person', 'target_id': 'u1'}))
    )
    assert result.status == 'completed' and ap.sent[-1][1:3] == ('person', 'u1')


@pytest.mark.asyncio
async def test_fixed_agent_ignores_routes(transcripts):
    ap = make_ap(bindings=[route('discard', '')])
    result = await ConversationScheduledExecutor(ap).execute(
        context(action(processor={'mode': 'agent', 'agent_uuid': 'agent-1'}))
    )
    assert result.status == 'completed' and ap.sent


# ----------------------------------------------------------------- outcomes


@pytest.mark.parametrize('answer', ['[NO_REPLY]', '', '  ', '<think>quiet</think>[NO_REPLY]'])
@pytest.mark.asyncio
async def test_no_reply_completes_without_delivery(answer, transcripts):
    ap = make_ap(bindings=[route('agent', 'agent-1')], answer=answer)
    result = await ConversationScheduledExecutor(ap).execute(context(action()))
    assert result.status == 'completed' and result.status_reason == 'agent_skipped'
    assert not ap.sent and not ap.monitoring and not transcripts


def _chunk(text, *, is_final=False, all_content=True, **extra):
    return provider_message.MessageChunk(
        role='assistant', content=text, all_content=text if all_content else None, is_final=is_final, **extra
    )


@pytest.mark.parametrize(
    'results',
    [
        # DifyAgent / CozeAgent / n8n / Tbox: cumulative snapshots, the last one final, no message.completed.
        [_chunk('Good'), _chunk('Good morning'), _chunk('Good morning!', is_final=True)],
        # Snapshot carried only in ``content``.
        [_chunk('Good morning!', is_final=True, all_content=False)],
        [
            _chunk('Good morning!', is_final=True, all_content=False).model_copy(
                update={'content': [provider_message.ContentElement.from_text('Good morning!')]}
            )
        ],
    ],
)
@pytest.mark.asyncio
async def test_streamed_answer_without_completed_message_is_delivered(results, transcripts):
    # #3728: streamed answers were ignored and the run recorded as agent_skipped.
    ap = make_ap(bindings=[route('agent', 'agent-1')], results=results)
    result = await ConversationScheduledExecutor(ap).execute(context(action()))

    assert result.status == 'completed' and result.status_reason != 'agent_skipped', result
    assert ap.sent == [('bot-1', 'group', 'g1', [{'type': 'Plain', 'text': 'Good morning!'}])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'results',
    [
        pytest.param(
            [
                _chunk('Good'),
                provider_message.MessageChunk(
                    role='assistant', content=' morning!', all_content='Good morning!', is_final=True
                ),
            ],
            id='delta',
        ),
        pytest.param(
            [provider_message.Message(role='assistant', content=text) for text in ('draft', 'Good morning!')],
            id='completed',
        ),
    ],
)
async def test_last_complete_answer_reaches_chat_and_history(transcripts, results):
    ap = make_ap(bindings=[route('agent', 'agent-1')], results=results)
    result = await ConversationScheduledExecutor(ap).execute(context(action()))

    assert result.status == 'completed'
    expected = [{'type': 'Plain', 'text': 'Good morning!'}]
    assert ap.sent == [('bot-1', 'group', 'g1', expected)], 'wrong final scheduled answer'
    assert [row['content'] for row in transcripts] == ['Good morning!']
    assert [row['message_content'] for row in ap.monitoring] == [expected]


@pytest.mark.asyncio
async def test_completed_message_still_wins_over_streamed_chunks(transcripts):
    results = [_chunk('draft', is_final=True), provider_message.Message(role='assistant', content='Good morning!')]
    ap = make_ap(bindings=[route('agent', 'agent-1')], results=results)
    await ConversationScheduledExecutor(ap).execute(context(action()))
    assert ap.sent == [('bot-1', 'group', 'g1', [{'type': 'Plain', 'text': 'Good morning!'}])]


@pytest.mark.asyncio
async def test_non_final_or_tool_call_chunks_are_not_delivered(transcripts):
    results = [
        _chunk('thinking about it'),
        _chunk(
            '',
            is_final=True,
            tool_calls=[
                provider_message.ToolCall(
                    id='t1', type='function', function=provider_message.FunctionCall(name='x', arguments='{}')
                )
            ],
        ),
    ]
    ap = make_ap(bindings=[route('agent', 'agent-1')], results=results)
    result = await ConversationScheduledExecutor(ap).execute(context(action()))
    assert result.status_reason == 'agent_skipped' and not ap.sent


@pytest.mark.asyncio
async def test_banned_conversation_skips(transcripts):
    ap = make_ap(bindings=[route('agent', 'agent-1')], policy=FakePolicy(banned={'group_g1'}))
    result = await ConversationScheduledExecutor(ap).execute(context(action()))
    assert result.status == 'skipped' and result.status_reason == 'session_banned'
    assert not ap.runs


@pytest.mark.asyncio
async def test_disabled_and_missing_bots(transcripts):
    ap = make_ap(bindings=[route('agent', 'agent-1')], bot_enabled=False)
    result = await ConversationScheduledExecutor(ap).execute(context(action()))
    assert result.status == 'skipped' and result.status_reason == 'bot_disabled'
    result = await ConversationScheduledExecutor(ap).execute(context(action(bot_uuid='missing')))
    assert result.status == 'failed' and result.status_reason == 'bot_not_found'


@pytest.mark.asyncio
async def test_outbound_filter_block_is_not_delivered(transcripts):
    ap = make_ap(bindings=[route('agent', 'agent-1')], policy=FakePolicy(blocked=True))
    result = await ConversationScheduledExecutor(ap).execute(context(action()))
    assert result.status == 'skipped' and result.status_reason == 'outbound_blocked'
    assert not ap.sent and not transcripts


@pytest.mark.asyncio
@pytest.mark.parametrize('isolated', [False, True])
@pytest.mark.parametrize('with_message', [False, True])
@pytest.mark.parametrize('failure_code', [None, 'cancelled', 'runner.error'])
async def test_scheduled_runner_terminal_output(transcripts, isolated, with_message, failure_code):
    ap = make_ap(bindings=[route('agent', 'agent-1')])

    async def run(event, binding, bound_plugins=None, adapter_context=None):
        if isolated:
            adapter_context['_on_run_created']('agent-run-1')
        if with_message:
            yield provider_message.Message(role='assistant', content='draft')
        observe = adapter_context['_result_observer']
        if failure_code is None:
            await observe({'type': 'run.cancelled', 'run_id': 'agent-run-1'})
            return
        terminal = {
            'type': 'run.failed',
            'run_id': 'agent-run-1',
            'data': {'error': 'stopped', 'code': failure_code, 'retryable': False},
        }
        await observe(terminal)
        await AgentResultNormalizer(ap).normalize(terminal, SimpleNamespace(id='runner-1'))

    ap.agent_run_orchestrator.run = run
    if isolated:
        spec = {'type': 'agent', 'agent_uuid': 'agent-1', 'prompt_template': 'Clean up'}
        result = await AgentScheduledExecutor(ap).execute(context(spec))
    else:
        result = await ConversationScheduledExecutor(ap).execute(context(action()))

    assert result.result_summary is None
    assert not ap.sent and not ap.monitoring and not transcripts
    if failure_code == 'runner.error':
        assert (result.status, result.status_reason) == ('failed', 'agent_execution_failed')
        assert result.error_bucket == ErrorBucket.TEMPORARY_UNAVAILABLE
        assert 'stopped' in result.error_message
    else:
        assert (result.status, result.status_reason) == ('cancelled', 'runner_cancelled')
        assert result.agent_run_id == 'agent-run-1'
        assert result.error_bucket is None


# ---------------------------------------------------------- legacy actions


@pytest.mark.asyncio
async def test_bot_message_goes_through_policy_transcript_and_monitoring(transcripts):
    ap = make_ap(bindings=[])
    spec = {
        'type': 'bot_message',
        'bot_uuid': 'bot-1',
        'target': {'target_type': 'person', 'target_id': 'u1'},
        'message_chain': [{'type': 'text', 'text': 'hello'}],
    }
    result = await BotMessageScheduledExecutor(ap).execute(context(spec))
    assert result.status == 'completed'
    assert ap.message_policy_mgr.policy.prepared
    assert ap.monitoring[0]['session_id'] == 'person_u1'
    assert transcripts[0]['conversation_id'] == 'person_u1' and transcripts[0]['content'] == 'hello'


@pytest.mark.asyncio
async def test_legacy_agent_task_with_delivery_runs_in_the_conversation(transcripts):
    ap = make_ap(bindings=[])
    spec = {
        'type': 'agent',
        'agent_uuid': 'agent-1',
        'prompt_template': 'Summarise the day',
        'conversation_mode': 'target_session',
        'response_delivery': {
            'mode': 'bot_target',
            'condition': 'always',
            'bot_uuid': 'bot-1',
            'target': {'target_type': 'group', 'target_id': 'g1'},
        },
    }
    result = await AgentScheduledExecutor(ap).execute(context(spec))
    assert result.status == 'completed', result
    event, _, adapter_context = ap.runs[0]
    assert event.conversation_id == 'group_g1'
    assert event.input.text is None and event.data['instruction'] == 'Summarise the day'
    assert isinstance(adapter_context['_execution_context'], ExecutionContext)
    assert ap.sent and transcripts[0]['conversation_id'] == 'group_g1'


@pytest.mark.asyncio
@pytest.mark.parametrize('fail', [False, True])
async def test_legacy_agent_task_without_delivery_has_a_trusted_context(transcripts, fail):
    ap = make_ap(bindings=[])
    calls = []

    async def run(event, binding, bound_plugins=None, adapter_context=None):
        calls.append((event, adapter_context))
        adapter_context['_on_run_created']('agent-run-42')
        if fail:
            raise RuntimeError('no output')
        yield provider_message.Message(role='assistant', content='done')

    ap.agent_run_orchestrator = SimpleNamespace(run=run)
    spec = {'type': 'agent', 'agent_uuid': 'agent-1', 'prompt_template': 'Clean up'}
    result = await AgentScheduledExecutor(ap).execute(context(spec))
    assert result.status == ('failed' if fail else 'completed'), result
    assert result.agent_run_id == 'agent-run-42'
    assert result.result_summary == (None if fail else 'done')
    event, adapter_context = calls[0]
    assert isinstance(adapter_context['_execution_context'], ExecutionContext)
    assert event.event_type == 'schedule.triggered' and event.input.text is None
    assert event.conversation_id == 'schedule_task-1'
    assert not ap.sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'name, kind, recipient, error, suppress',
    [
        ('platform_send_message', 'group', 'g1', None, True),
        ('platform_send_message', 'group', ' g1 ', None, True),
        ('platform_send_message', 'group', ' g2 ', None, False),
        ('platform_send_message', 'person', ' g1 ', None, False),
        ('platform_send_message', 'group', 'g2', None, False),
        ('platform_send_message', 'person', 'g1', None, False),
        ('platform_send_message', 'group', 'g1', 'failed', False),
        ('list_skills', 'group', 'g1', None, False),
        ('send_message', 'group', 'g1', None, True),
        ('event_reply', None, None, None, True),
        ('reply_message', None, None, None, True),
    ],
)
async def test_only_successful_send_to_scheduled_chat_suppresses_delivery(
    transcripts, name, kind, recipient, error, suppress
):
    ap = make_ap(bindings=[route('agent', 'agent-1')])

    async def run(event, binding, bound_plugins=None, adapter_context=None):
        observe = adapter_context['_result_observer']
        params = {'text': 'hello'}
        if kind:
            params.update(target_type=kind, target_id=recipient)
        data = {'tool_name': name, 'tool_call_id': 'x'}
        await observe({'type': 'tool.call.started', 'data': {**data, 'parameters': params}})
        await observe({'type': 'tool.call.completed', 'data': {**data, 'error': error}})
        yield provider_message.Message(role='assistant', content='hello')

    ap.agent_run_orchestrator.run = run
    result = await ConversationScheduledExecutor(ap).execute(context(action()))
    assert result.status == 'completed'
    assert (result.status_reason == 'agent_sent') == suppress
    assert len(ap.sent) == (0 if suppress else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'completions, expected, auto',
    [
        pytest.param([('progress', True)], ['working', 'done'], True, id='progress'),
        pytest.param([('final', True), ('progress', False)], ['done'], False, id='reverse'),
        pytest.param([('final', False), ('progress', True)], ['working', 'done'], True, id='failed-final'),
    ],
)
async def test_tool_and_scheduler_deliver_final_answer_once(transcripts, completions, expected, auto):
    # Trace original arguments, execute the real tool and observe the adapter handoff.
    ap = make_ap(bindings=[route('agent', 'agent-1')])
    delivered = []

    async def send(target_type, target_id, message):
        delivered.append((target_type, target_id, str(message)))

    bot = SimpleNamespace(adapter=SimpleNamespace(get_supported_apis=lambda: ['send_message'], send_message=send))
    tools = SimpleNamespace(platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=bot)))

    async def run(event, binding, bound_plugins=None, adapter_context=None):
        observe = adapter_context['_result_observer']
        session = {'authorization': {'bot_id': event.bot_id}}
        started = {name for name, _ in completions}
        requests = {}
        # Start in request order even when completion order is reversed.
        for call_id, text in [('progress', 'working'), ('final', 'done')]:
            if call_id not in started:
                continue
            params = {'target_type': 'group', 'target_id': ' g1 ', 'text': text}
            data = {'tool_name': 'platform_send_message', 'tool_call_id': call_id, 'parameters': params}
            requests[call_id] = data
            await observe({'type': 'tool.call.started', 'data': data})
        for call_id, success in completions:
            data = requests[call_id]
            if success:
                await execute_platform_tool(
                    tools, adapter_context['_execution_context'], session, data['tool_name'], data['parameters']
                )
            await observe(
                {
                    'type': 'tool.call.completed',
                    'data': {
                        'tool_name': data['tool_name'],
                        'tool_call_id': call_id,
                        'error': None if success else 'failed',
                    },
                }
            )
        yield provider_message.Message(role='assistant', content='done')

    ap.agent_run_orchestrator.run = run
    result = await ConversationScheduledExecutor(ap).execute(context(action()))
    delivered.extend((kind, dest, chain[0]['text']) for _, kind, dest, chain in ap.sent)
    assert delivered == [('group', 'g1', text) for text in expected], 'incorrect scheduled delivery sequence'
    assert result.status == 'completed'
    assert len(ap.sent) == int(auto)
    assert (result.status_reason == 'agent_sent') == (not auto)
    assert [row['content'] for row in transcripts] == (['done'] if auto else [])
    assert len(ap.monitoring) == len(transcripts)
