"""Verify SDK replies and delivery diagnostics across the pipeline response boundary."""

from types import SimpleNamespace

import pytest
from langbot_plugin.api.entities.builtin.platform.message import File, MessageChain, Plain
from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, Message, MessageChunk, ToolCall
from langbot_plugin.api.entities.builtin.provider.session import Session
from langbot_plugin.api.entities.context import EventContext

from langbot.pkg.pipeline import pipelinemgr as _pipelines  # noqa: F401
from langbot.pkg.pipeline import plugin_diagnostics
from langbot.pkg.pipeline.entities import ResultType
from langbot.pkg.pipeline.wrapper.wrapper import ResponseWrapper
from tests.factories.message import group_text_query, text_chain, text_query

pytestmark = pytest.mark.asyncio

AUTHOR = {'author': 'tester', 'name': 'demo'}
OBSERVER = {'author': 'observer', 'name': 'listener'}
SOURCE = {'kind': 'reply_message_chain', 'plugin': AUTHOR}


async def wrap(query, edit=None):
    events = []
    delivered = []

    async def get_session(query):
        return Session(
            launcher_type=query.launcher_type,
            launcher_id=query.launcher_id,
            sender_id=query.sender_id,
            use_prompt_name='default',
            using_conversation=None,
            conversations=[],
        )

    async def emit_event(event, bound_plugins):
        # A plugin can return a different event object across the SDK boundary.
        ctx = EventContext.model_validate(EventContext.from_event(event).model_dump())
        events.append((ctx.event, bound_plugins))
        if edit:
            edit(ctx)
        return ctx

    app = SimpleNamespace(
        sess_mgr=SimpleNamespace(get_session=get_session), plugin_connector=SimpleNamespace(emit_event=emit_event)
    )
    stage = ResponseWrapper(app)
    await stage.initialize(query.pipeline_config)
    async for step in stage.process(query, 'ResponseWrapper'):
        if step.result_type == ResultType.INTERRUPT:
            delivered.append(None)
        else:
            assert step.result_type == ResultType.CONTINUE
            delivered.append(str(step.new_query.resp_message_chain[-1]))
    return delivered, events


async def delivery_failure(query, index):
    reports = []

    async def notify_plugin_diagnostic(payload):
        reports.append(payload)

    app = SimpleNamespace(plugin_connector=SimpleNamespace(notify_plugin_diagnostic=notify_plugin_diagnostic))
    await plugin_diagnostics.notify_response_delivery_failure(
        app, query, index, query.resp_message_chain[index], RuntimeError('delivery failed')
    )
    return reports


@pytest.mark.parametrize(('role', 'expected'), [('command', '[bot] Help'), ('plugin', 'Help')])
async def test_only_commands_get_the_bot_prefix(role, expected):
    query = text_query(resp_messages=[Message(role=role, content='Help')], resp_message_chain=[])
    assert await wrap(query) == ([expected], [])


async def test_direct_reply_preserves_components_and_attributes_only_the_new_delivery():
    previous = text_chain('older')
    reply = MessageChain([Plain(text='Report'), File(name='report.txt', base64='YQ==')])
    query = text_query(resp_messages=[previous, reply], resp_message_chain=[previous])
    plugin_diagnostics.record_pending_plugin_response_source(
        query, reply, [SOURCE], event_name='PersonNormalMessageReceived'
    )
    delivered, events = await wrap(query)
    assert not events and delivered == [str(reply)]
    assert query.resp_message_chain == [previous, reply]
    assert await delivery_failure(query, 0) == []
    reports = await delivery_failure(query, 1)
    assert len(reports) == 1
    report = reports[0]
    assert report['plugin'] == AUTHOR
    assert report['query']['event_name'] == 'PersonNormalMessageReceived'
    assert report['details']['message_component_types'] == ['Plain', 'File']
    assert 'attribution_warning' not in report['details']
    assert '_plugin_response_sources' not in query.variables
    assert '_plugin_pending_response_sources' not in query.variables


@pytest.mark.parametrize('message', [Message, MessageChunk])
@pytest.mark.parametrize('prevent', [False, True])
async def test_returned_context_controls_group_replies(message, prevent):
    def edit(ctx):
        ctx.event.reply_message_chain = text_chain('revised')
        if prevent:
            ctx.prevent_default()

    query = group_text_query(
        sender_id=123,
        group_id=456,
        resp_messages=[message(role='assistant', content='original')],
        resp_message_chain=[],
    )
    object.__setattr__(query, '_listener_plugins', ['tester/demo'])
    delivered, events = await wrap(query, edit)
    assert len(events) == 1
    event, listeners = events[0]
    assert listeners == ['tester/demo']
    assert (event.event_name, event.response_text, event.funcs_called) == ('NormalMessageResponded', 'original', [])
    assert (event.launcher_type, event.launcher_id, event.sender_id) == ('group', 456, 123)
    assert delivered == ([None] if prevent else ['revised'])
    assert [str(chain) for chain in query.resp_message_chain] == ([] if prevent else ['revised'])


@pytest.mark.parametrize('legacy', [False, True])
async def test_diagnostics_prefer_the_reply_author_and_label_legacy_fallback(legacy):
    def replace(ctx):
        ctx.event.reply_message_chain = text_chain('revised')
        object.__setattr__(
            ctx, '_emitted_plugins', [{'manifest': {'metadata': OBSERVER}, 'plugin_config': {'token': 'private-value'}}]
        )
        if not legacy:
            object.__setattr__(ctx, '_response_sources', [SOURCE])

    query = text_query(resp_messages=[Message(role='assistant', content='original')], resp_message_chain=[])
    await wrap(query, replace)
    reports = await delivery_failure(query, 0)
    assert len(reports) == 1
    report = reports[0]
    assert report['plugin'] == (OBSERVER if legacy else AUTHOR)
    assert report['query']['event_name'] == 'NormalMessageResponded'
    assert report['details']['message_preview'] == 'revised'
    assert ('attribution_warning' in report['details']) == legacy
    assert 'private-value' not in str(report)
    assert '_plugin_response_sources' not in query.variables


@pytest.mark.parametrize('content', [None, ''])
async def test_no_output_or_plugin_event_for_empty_replies(content):
    query = text_query(resp_messages=[Message(role='assistant', content=content)], resp_message_chain=[])
    assert await wrap(query) == ([], [])
    assert query.resp_message_chain == []


@pytest.mark.parametrize(
    ('content', 'options', 'expected'),
    [
        ('Working', {}, ['Working']),
        ('Working', {'track-function-calls': True}, ['Working', 'Calling lookup, summarize...']),
        ('Working', {'track-function-calls': True, 'activity-enabled': True}, ['Working']),
        ('Working', {'track-function-calls': True, 'activity-enabled': False}, ['Working']),
        (None, {'track-function-calls': True, 'tool-call-hint': 'Using {tools}'}, ['Using lookup, summarize']),
    ],
)
async def test_tool_notices_follow_output_settings_and_keep_function_order(content, options, expected):
    tools = [
        ToolCall(id=name, type='function', function=FunctionCall(name=name, arguments='{}'))
        for name in ('lookup', 'summarize')
    ]
    query = text_query(
        resp_messages=[Message(role='assistant', content=content, tool_calls=tools)],
        resp_message_chain=[],
        pipeline_config={'output': {'misc': options}},
    )
    delivered, events = await wrap(query)
    assert delivered == expected
    assert [event.response_text for event, _ in events] == expected
    assert all(event.funcs_called == ['lookup', 'summarize'] for event, _ in events)
