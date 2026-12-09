from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.api.entities.builtin.command.context import CommandReturn
from langbot_plugin.api.entities.builtin.platform.message import At, MessageChain, Plain
from langbot_plugin.api.entities.builtin.provider.message import Message

from langbot.pkg.agent.runner import run_recovery
from langbot.pkg.agent.runner.binding_resolver import AgentBindingResolver
from langbot.pkg.agent.runner.host_models import AgentEventEnvelope
from langbot.pkg.agent.runner.pipeline_entry import build_pipeline_query
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.pipeline.controller import Controller
from langbot.pkg.pipeline.entities import ResultType
from langbot.pkg.pipeline.process.command_settings import get_bot_command_settings
from langbot.pkg.pipeline.process.handlers.command import CommandHandler
from tests.factories import command_query
from tests.unit_tests.agent.test_orchestrator_integration import make_descriptor
from tests.unit_tests.agent.test_run_recovery import _make_recovery_event_snapshot


@pytest.mark.asyncio
async def test_overlapping_prefix_routes_and_streams_command_results(mock_app):
    query = command_query(bot_uuid='bot')
    query.message_chain = MessageChain([At(target='bot'), Plain(text=' !!He'), Plain(text='lp   one ')])
    lookup = AsyncMock(return_value=SimpleNamespace(command_settings={'prefixes': ['!', '', '!!', None]}))
    mock_app.platform_mgr = SimpleNamespace(get_bot_by_uuid=lookup)

    async def execute(**kwargs):
        yield CommandReturn(error='command failed', text='unused')
        yield CommandReturn(text='ok')
        yield CommandReturn(image_url='https://example.org/i')
        yield CommandReturn(image_base64='eA==')
        yield CommandReturn(file_url='https://example.org/f', file_name='file.txt')
        yield CommandReturn()

    mock_app.cmd_mgr = SimpleNamespace(execute=Mock(wraps=execute))
    assert await Controller(mock_app)._command_name(query) == 'help'
    results = [result async for result in CommandHandler(mock_app).handle(query)]
    lookup.assert_awaited_once_with(query._execution_context, 'bot')
    mock_app.cmd_mgr.execute.assert_called_once_with(
        command_text='Help   one',
        full_command_text='!!Help   one',
        query=query,
        session=mock_app.sess_mgr.get_session.return_value,
    )
    assert [r.result_type for r in results] == [ResultType.CONTINUE] * 5 + [ResultType.INTERRUPT]
    assert all(r.new_query is query for r in results)
    error, *media = query.resp_messages
    assert all(message.role == 'command' for message in query.resp_messages)
    assert error.content == 'command failed'
    assert [item.model_dump(exclude_none=True) for (item,) in (msg.content for msg in media)] == [
        {'type': 'text', 'text': 'ok'},
        {'type': 'image_url', 'image_url': {'url': 'https://example.org/i'}},
        {'type': 'image_base64', 'image_base64': 'eA=='},
        {'type': 'file_url', 'file_url': 'https://example.org/f', 'file_name': 'file.txt'},
    ]


@pytest.mark.asyncio
async def test_disabled_bot_fallback_is_scoped_and_cached(mock_app):
    query = command_query(bot_uuid='bot')
    mock_app.platform_mgr = SimpleNamespace(get_bot_by_uuid=AsyncMock(side_effect=LookupError()))
    get_bot = AsyncMock(return_value={'command_settings': {'enabled': False, 'prefixes': [' ', 12]}})
    mock_app.bot_service = SimpleNamespace(get_bot=get_bot)
    assert await get_bot_command_settings(mock_app, query) == (False, ['/'])
    assert await Controller(mock_app)._command_name(query) is None
    get_bot.assert_awaited_once_with(query.workspace_uuid, 'bot', include_secret=False)


@pytest.fixture
def recovery(monkeypatch):
    descriptor = make_descriptor()
    descriptor.capabilities.tool_calling = False
    descriptor.raw_manifest = {'metadata': {'supports_resume': True}}
    context = ExecutionContext(instance_uuid='instance', workspace_uuid='workspace-test', placement_generation=2)
    snapshot = _make_recovery_event_snapshot(
        reply_target={'target_type': 'group', 'target_id': 'room', 'message_id': '17'}
    )
    pipeline = {
        'config': {'ai': {'runner': {'id': descriptor.id}}, 'output': {'misc': {'quote-origin': True}}},
        'extensions_preferences': {'enable_all_plugins': False, 'plugins': [{'author': 'test', 'name': 'allowed'}]},
    }
    auth = {'processor_type': 'pipeline', 'processor_id': 'pipe', 'recovery_event': snapshot}
    store = AsyncMock()
    store.get_run_authorization.return_value = auth
    store.create_recovery_run.return_value = ({'status': 'queued'}, True)
    monkeypatch.setattr(run_recovery, 'RunLedgerStore', lambda engine: store)
    adapter = SimpleNamespace(get_message=AsyncMock(return_value='original'), reply_message=AsyncMock())
    ap = SimpleNamespace(
        persistence_mgr=SimpleNamespace(get_db_engine=Mock()),
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=context)),
        pipeline_service=SimpleNamespace(get_pipeline=AsyncMock(return_value=pipeline)),
        agent_run_orchestrator=SimpleNamespace(
            registry=SimpleNamespace(get=AsyncMock(return_value=descriptor)), binding_resolver=AgentBindingResolver()
        ),
        bot_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter))),
        pipeline_mgr=SimpleNamespace(prepare_pipeline=AsyncMock()),
        task_mgr=SimpleNamespace(create_user_task=Mock()),
    )
    source = dict(
        status='failed',
        run_id='old',
        binding_id='original-binding',
        runner_id=descriptor.id,
        workspace_id=context.workspace_uuid,
        bot_id=snapshot['bot_id'],
    )
    return SimpleNamespace(
        ap=ap, auth=auth, store=store, adapter=adapter, source=source, context=context, pipeline=pipeline
    )


@pytest.mark.asyncio
async def test_system_event_uses_chat_binding_and_plugin_selection(recovery):
    r = recovery
    event = AgentEventEnvelope.model_validate({**r.auth['recovery_event'], 'event_type': 'system.scheduled'})
    query, binding, plugins = await build_pipeline_query(r.ap, r.context, event, 'pipe', r.pipeline)
    assert plugins == query.variables['_pipeline_bound_plugins'] == ['test/allowed']
    assert binding.runner_id == r.source['runner_id']
    assert event.event_type in binding.event_types
    assert query.pipeline_uuid == binding.processor_id == 'pipe'
    assert query.user_message.content == event.input.text
    r.ap.agent_run_orchestrator.registry.get.assert_awaited_once_with(r.context, binding.runner_id, plugins)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('case', 'error'),
    [
        ('redacted', 'complete durable input'),
        ('runner', 'Runner has changed'),
        ('count', 'bounded context'),
        ('bytes', 'bounded context'),
        ('missing-original', 'restore the original'),
    ],
)
async def test_recovery_rejections_precede_child_creation(recovery, case, error):
    r = recovery
    entry = {'type': 'run.failed', 'source': 'runner', 'sequence': 9, 'data': {}}
    r.store.page_run_events.return_value = ([entry], 9, None, False)
    if case == 'redacted':
        r.auth['recovery_event']['data'] = {'nested': [{'content_redacted': True}]}
    elif case == 'runner':
        r.source['runner_id'] = 'previous-runner'
    elif case == 'count':
        r.auth['recovery_checkpoint'] = [entry] * 1000
    elif case == 'bytes':
        entry['data']['text'] = 'x' * (1024 * 1024)
    else:
        del r.auth['recovery_event']['delivery']['reply_target']['message_id']
    with pytest.raises(ValueError, match=error):
        await run_recovery.dispatch_recovery(r.ap, r.source, resume=True)
    r.store.create_recovery_run.assert_not_awaited()
    r.ap.task_mgr.create_user_task.assert_not_called()


@pytest.mark.asyncio
async def test_resume_at_count_limit_restores_quote_from_durable_target(recovery):
    r = recovery
    prior = {'type': 'tool.call.started', 'data': {'tool_call_id': 't'}}
    r.auth['recovery_checkpoint'] = [{'type': 'progress', 'data': {}}] * 998 + [prior]
    done = {'type': 'tool.call.completed', 'source': 'runner', 'sequence': 7, 'data': {'tool_call_id': 't'}}
    r.store.page_run_events.side_effect = [
        ([done], 7, None, True),
        ([{'source': 'host', 'sequence': 8}], 8, None, False),
    ]
    reply = Message(role='assistant', content='restored')

    async def run(event, binding, plugins, adapter_context):
        assert binding.binding_id == r.source['binding_id']
        assert event.delivery.supports_streaming is False
        request = adapter_context['_recovery']['request']
        assert request['events'] == [*r.auth['recovery_checkpoint'], done]
        assert request['from_sequence'] == 7
        yield reply

    async def deliver(query, result):
        assert result is reply
        await query.adapter.reply_message(query.message_event, result.content, quote_origin=True)

    r.ap.agent_run_orchestrator.run = run
    r.ap.pipeline_mgr.prepare_pipeline.return_value = SimpleNamespace(deliver_runner_result=deliver)
    record = await run_recovery.dispatch_recovery(r.ap, r.source, resume=True, from_sequence=7)
    await r.ap.task_mgr.create_user_task.call_args.args[0]
    assert record == {'status': 'queued'}
    r.adapter.get_message.assert_awaited_once_with(chat_type='group', chat_id='room', message_id='17')
    r.adapter.reply_message.assert_awaited_once_with('original', 'restored', quote_origin=True)
