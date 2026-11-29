import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.pipeline import activity
from langbot.pkg.message_policy.runtime import MessagePolicyRuntime


def setup(monkeypatch, config):
    context = SimpleNamespace(workspace_uuid='workspace-a')
    monkeypatch.setattr(activity, 'get_query_execution_context', lambda query: context)
    language = AsyncMock(return_value='zh_Hans')
    monkeypatch.setattr(activity, 'get_workspace_language', language)
    monkeypatch.setattr(activity, 'ensure_execution_binding_active', AsyncMock())
    ap = SimpleNamespace(logger=Mock())
    policy = MessagePolicyRuntime(ap, {})
    ap.message_policy_mgr = SimpleNamespace(for_query=AsyncMock(return_value=policy))
    query = SimpleNamespace(
        pipeline_config={'output': {'misc': config}},
        adapter=SimpleNamespace(reply_message=AsyncMock(), is_stream_output_supported=AsyncMock(return_value=False)),
        resp_messages=[],
        message_event=object(),
    )
    return ap, query, language


@pytest.mark.asyncio
async def test_switch_language_custom_and_failure(monkeypatch):
    config = {}
    ap, query, language = setup(monkeypatch, config)
    await activity.notify_activity(ap, query, 'knowledge', 'docs')
    query.adapter.reply_message.assert_not_called()
    config['activity-enabled'] = True
    await activity.notify_activity(ap, query, 'knowledge', 'docs')
    language.assert_awaited_with(ap, 'workspace-a')
    args = query.adapter.reply_message.call_args.kwargs
    assert args['message_source'] is query.message_event
    assert '正在查询知识库：docs' in str(args['message'])
    config['tool-call-hint'] = 'Custom {tools} {literal}'
    await activity.notify_activity(ap, query, 'tool', 'search')
    assert str(query.adapter.reply_message.call_args.kwargs['message']) == 'Custom search {literal}'
    config['activity-tool'] = False
    query.adapter.reply_message.reset_mock()
    await activity.notify_activity(ap, query, 'tool', 'search')
    query.adapter.reply_message.assert_not_called()
    query.adapter.reply_message.side_effect = RuntimeError('offline')
    await activity.notify_activity(ap, query, 'knowledge', 'docs')
    ap.logger.debug.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'source,label',
    [
        ('plugin', '插件'),
        ('mcp', 'MCP'),
        ('native', '内置'),
        ('skill', '技能'),
        ('platform', '平台'),
    ],
)
async def test_optional_source(monkeypatch, source, label):
    config = {'activity-enabled': True}
    ap, query, _ = setup(monkeypatch, config)
    await activity.notify_activity(ap, query, 'tool', 'search', source=source, source_name='Example')
    assert 'Example' not in str(query.adapter.reply_message.call_args.kwargs['message'])
    config['activity-show-source'] = True
    await activity.notify_activity(ap, query, 'tool', 'search', source=source, source_name='Example')
    text = str(query.adapter.reply_message.call_args.kwargs['message'])
    assert text == f'🛠️ Agent 正在调用工具：search · {label}: Example'
    assert '\n' not in text


@pytest.mark.asyncio
async def test_progress_does_not_use_final_reply(monkeypatch):
    ap, query, _ = setup(monkeypatch, {'activity-enabled': True})
    query.adapter.reply_progress = AsyncMock()
    await activity.notify_activity(ap, query, 'tool', 'exec')
    query.adapter.reply_progress.assert_awaited_once()
    query.adapter.reply_message.assert_not_called()


@pytest.mark.asyncio
async def test_repeated_operations_are_serialized_and_cancelled(monkeypatch):
    ap, query, _ = setup(monkeypatch, {'activity-enabled': True})
    sent = []
    active = 0

    async def send(message_source, message, quote_origin):
        nonlocal active
        active += 1
        assert active == 1
        await asyncio.sleep(0)
        sent.append(str(message))
        active -= 1

    query.adapter.reply_message.side_effect = send
    await asyncio.gather(
        activity.notify_activity(ap, query, 'knowledge', 'docs'),
        activity.notify_activity(ap, query, 'tool', 'search'),
        activity.notify_activity(ap, query, 'knowledge', 'docs'),
    )
    assert len(sent) == 3
    assert sent[0] == sent[2]
    assert 'search' in sent[1]
    query.adapter.reply_message.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await activity.notify_activity(ap, query, 'tool', 'search')
    assert not query._activity_notice_lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize('knowledge,tool', [(False, True), (True, False), (False, False), (True, True)])
async def test_category_switches(monkeypatch, knowledge, tool):
    ap, query, _ = setup(
        monkeypatch,
        {
            'activity-enabled': True,
            'activity-knowledge': knowledge,
            'activity-tool': tool,
        },
    )
    await activity.notify_activity(ap, query, 'knowledge', 'docs')
    await activity.notify_activity(ap, query, 'tool', 'search')
    assert query.adapter.reply_message.await_count == int(knowledge) + int(tool)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'source,owner,action,expected',
    [
        ('plugin', 'langbot-team/AgenticRAG', 'query', 2),
        ('plugin', 'langbot-team/AgenticRAG', 'list', 1),
        ('plugin', 'other/AgenticRAG', 'list', 1),
        ('mcp', 'langbot-team/AgenticRAG', 'list', 1),
    ],
)
async def test_each_tool_and_retrieval_has_its_own_notice(monkeypatch, source, owner, action, expected):
    from langbot.pkg.provider.tools.toolmgr import ToolManager

    ap, query, _ = setup(monkeypatch, {'activity-enabled': True})
    manager = SimpleNamespace(ap=ap, _record_tool_call=AsyncMock(), _trace_tool_call=Mock())

    async def invoke():
        if action == 'query':
            await activity.notify_activity(ap, query, 'knowledge', 'docs')
        return 'result'

    result = await ToolManager._invoke_tool_with_monitoring(
        manager,
        source=source,
        source_id=owner,
        name='query_knowledge',
        parameters={'action': action},
        query=query,
        invoke=invoke,
    )
    assert result == 'result'
    assert query.adapter.reply_message.await_count == expected
    notices = [str(call.kwargs['message']) for call in query.adapter.reply_message.await_args_list]
    assert notices[0] == '🛠️ Agent 正在调用工具：query_knowledge'
    if action == 'query':
        assert notices[1] == '🔍 Agent 正在查询知识库：docs'
    manager._record_tool_call.assert_awaited_once()


@pytest.mark.asyncio
async def test_notice_honors_bot_quote_policy(monkeypatch):
    ap, query, _ = setup(monkeypatch, {'activity-enabled': True})
    policy = ap.message_policy_mgr.for_query.return_value
    policy.policy['output']['misc']['quote-origin'] = True
    await activity.notify_activity(ap, query, 'tool', 'search')
    assert query.adapter.reply_message.call_args.kwargs['quote_origin'] is True
    activity.ensure_execution_binding_active.assert_awaited_once()


@pytest.mark.asyncio
async def test_stale_binding_suppresses_notice(monkeypatch):
    ap, query, _ = setup(monkeypatch, {'activity-enabled': True})
    activity.ensure_execution_binding_active.side_effect = RuntimeError('stale placement')
    await activity.notify_activity(ap, query, 'tool', 'search')
    query.adapter.reply_message.assert_not_called()
    ap.logger.debug.assert_called_once()


@pytest.mark.asyncio
async def test_concurrent_workspace_languages_are_isolated(monkeypatch):
    from langbot.pkg.i18n import language_scope, t

    ap, first, _ = setup(monkeypatch, {'activity-enabled': True})
    second = SimpleNamespace(**vars(first))
    first.workspace_uuid, second.workspace_uuid = 'zh', 'en'
    first.adapter = SimpleNamespace(reply_message=AsyncMock(), is_stream_output_supported=AsyncMock(return_value=False))
    second.adapter = SimpleNamespace(
        reply_message=AsyncMock(), is_stream_output_supported=AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        activity, 'get_query_execution_context', lambda q: SimpleNamespace(workspace_uuid=q.workspace_uuid)
    )

    async def language(ap, workspace):
        await asyncio.sleep(0)
        return 'zh_Hans' if workspace == 'zh' else 'en_US'

    monkeypatch.setattr(activity, 'get_workspace_language', language)
    with language_scope('en_US'):
        await asyncio.gather(
            activity.notify_activity(ap, first, 'tool', 'search'),
            activity.notify_activity(ap, second, 'tool', 'search'),
        )
        assert t('Agent is calling tool: {tools}', tools='x') == 'Agent is calling tool: x'
    assert '正在调用' in str(first.adapter.reply_message.call_args.kwargs['message'])
    assert str(second.adapter.reply_message.call_args.kwargs['message']) == '🛠️ Agent is calling tool: search'


@pytest.mark.asyncio
async def test_notice_terminal_override_and_progress_do_not_follow_previous_chunk(monkeypatch):
    ap, query, _ = setup(monkeypatch, {'activity-enabled': True})
    policy = ap.message_policy_mgr.for_query.return_value
    query.adapter.is_stream_output_supported.return_value = True
    query.adapter.reply_message_chunk = AsyncMock()
    query.resp_messages = [SimpleNamespace(is_final=False)]
    await policy.send_notice(query, 'stopped', is_final=True)
    assert query.adapter.reply_message_chunk.call_args.kwargs['is_final'] is True
    query.resp_messages[-1].is_final = True
    query.adapter.reply_progress = AsyncMock()
    await activity.notify_activity(ap, query, 'tool', 'search')
    query.adapter.reply_progress.assert_awaited_once()
    assert query.adapter.reply_message_chunk.await_count == 1


@pytest.mark.asyncio
async def test_wecom_progress_keeps_stream_open():
    from langbot.pkg.platform.adapters.wecombot.adapter import WecomBotAdapter

    adapter = SimpleNamespace(reply_message_chunk=AsyncMock())
    source, message = object(), object()
    await WecomBotAdapter.reply_progress(adapter, source, message, quote_origin=True)
    adapter.reply_message_chunk.assert_awaited_once_with(source, None, message, quote_origin=True, is_final=False)


def test_activity_config_stays_in_chat_when_splitting_bot_policy():
    from langbot.pkg.message_policy.schema import split_legacy_config

    original = {
        'output': {
            'misc': {
                'activity-enabled': True,
                'activity-tool': False,
                'activity-knowledge': True,
                'activity-show-source': True,
                'knowledge-retrieval-hint': 'Find {name}',
                'quote-origin': True,
            }
        }
    }
    chat, policy = split_legacy_config(original)
    assert chat['output']['misc']['activity-enabled'] is True
    assert chat['output']['misc']['activity-tool'] is False
    assert chat['output']['misc']['knowledge-retrieval-hint'] == 'Find {name}'
    assert 'activity-enabled' not in policy['output']['misc']
    assert policy['output']['misc']['quote-origin'] is True


@pytest.mark.asyncio
async def test_custom_knowledge_hint_preserves_literal_braces(monkeypatch):
    ap, query, _ = setup(monkeypatch, {'activity-enabled': True, 'knowledge-retrieval-hint': 'Find {name} {literal}'})
    await activity.notify_activity(ap, query, 'knowledge', 'docs')
    assert str(query.adapter.reply_message.call_args.kwargs['message']) == 'Find docs {literal}'


@pytest.mark.asyncio
async def test_group_notice_uses_policy_mention(monkeypatch):
    from tests.factories.message import group_message_event, text_chain
    from langbot_plugin.api.entities.builtin.platform.message import At

    ap, query, _ = setup(monkeypatch, {'activity-enabled': True})
    query.message_event = group_message_event(text_chain('hello'), sender_id='member')
    policy = ap.message_policy_mgr.for_query.return_value
    policy.policy['output']['misc']['at-sender'] = True
    await activity.notify_activity(ap, query, 'tool', 'search')
    message = query.adapter.reply_message.call_args.kwargs['message']
    assert isinstance(message[0], At)
    assert message[0].target == 'member'


@pytest.mark.asyncio
async def test_timeout_releases_lock_for_next_operation(monkeypatch):
    ap, query, _ = setup(monkeypatch, {'activity-enabled': True})
    timeout = asyncio.timeout
    monkeypatch.setattr(activity.asyncio, 'timeout', lambda seconds: timeout(0.01))

    async def blocked(**kwargs):
        await asyncio.Event().wait()

    query.adapter.reply_message.side_effect = blocked
    await activity.notify_activity(ap, query, 'knowledge', 'docs')
    assert not query._activity_notice_lock.locked()
    ap.logger.debug.assert_called_once()
    query.adapter.reply_message.side_effect = None
    await activity.notify_activity(ap, query, 'tool', 'search')
    assert query.adapter.reply_message.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('config', [None, {}, {'output': None}, {'output': {'misc': None}}])
async def test_event_queries_without_chat_config_do_not_notify(monkeypatch, config):
    ap, query, language = setup(monkeypatch, {})
    query.pipeline_config = config
    await activity.notify_activity(ap, query, 'tool', 'exec')
    language.assert_not_called()
    query.adapter.reply_message.assert_not_called()
