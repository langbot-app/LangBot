from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import langbot.pkg.pipeline.pipelinemgr  # noqa: F401
from langbot.pkg.message_policy import schema
from langbot.pkg.message_policy.runtime import FilterVerdict, MessagePolicyRuntime
from langbot.pkg.pipeline.cntfilter import entities as filter_entities
from langbot.pkg.pipeline import plugin_diagnostics
from langbot_plugin.api.entities.builtin.provider import message as provider_message
from tests.factories import group_text_query, text_query


def runtime(policy=None):
    app = SimpleNamespace(logger=Mock())
    return MessagePolicyRuntime(app, policy or schema.neutral_policy(), bot_uuid='bot-1', route_id='route-1')


@pytest.mark.parametrize(
    ('mode', 'entries', 'launcher', 'launcher_id', 'sender_id', 'allowed'),
    [
        ('whitelist', ['person_7'], 'person', 7, 9, True),
        ('whitelist', ['*_9'], 'group', 100, 9, True),
        ('blacklist', ['group_*'], 'group', 100, 9, False),
        ('blacklist', ['person_7'], 'person', 7, 9, False),
    ],
)
def test_check_access_applies_list_mode_and_wildcards(mode, entries, launcher, launcher_id, sender_id, allowed):
    policy = schema.neutral_policy()
    policy['trigger']['access-control'] = {'mode': mode, 'blacklist': [], 'whitelist': []}
    policy['trigger']['access-control'][mode] = entries

    verdict = runtime(policy).check_access(launcher, launcher_id, sender_id)

    assert verdict.allowed is allowed
    if not allowed:
        assert f'{launcher}_{launcher_id}' in verdict.console_notice


@pytest.mark.parametrize('mode', ['blacklist', 'whitelist'])
def test_access_notes_do_not_change_matching(mode):
    policy = schema.neutral_policy()
    access = policy['trigger']['access-control']
    access.update({'mode': mode, mode: ['person_7'], f'{mode}-notes': [{'entry': 'person_7', 'note': 'group_*'}]})
    guard = runtime(policy)
    assert guard.check_access('person', 7, 7).allowed is (mode == 'whitelist')
    assert guard.check_access('group', 42, 7).allowed is (mode == 'blacklist')


def test_attach_overlays_policy_without_mutating_pipeline_config():
    policy = schema.neutral_policy()
    policy['plugins'] = {'enable_all': False, 'plugins': [{'author': 'a', 'name': 'p'}]}
    policy['output']['misc']['at-sender'] = True
    query = text_query('hello')
    original = {'ai': {'runner': {'id': 'runner'}}, 'output': {'misc': {'remove-think': True}}}

    runtime(policy).attach(query, original)

    assert query.pipeline_config['ai'] is original['ai']
    assert query.pipeline_config['output']['misc']['remove-think'] is True
    assert query.pipeline_config['output']['misc']['at-sender'] is True
    assert query._listener_plugins == ['a/p']
    assert original == {'ai': {'runner': {'id': 'runner'}}, 'output': {'misc': {'remove-think': True}}}


@pytest.mark.asyncio
async def test_admit_rejects_access_before_rate_limit_or_filter_work():
    policy = schema.neutral_policy()
    policy['trigger']['access-control'] = {'mode': 'whitelist', 'blacklist': [], 'whitelist': ['person_1']}
    limiter = SimpleNamespace(
        would_drop=Mock(return_value=True), require_access=AsyncMock(), release_access=AsyncMock()
    )
    runtime_instance = MessagePolicyRuntime(SimpleNamespace(logger=Mock()), policy, rate_limiter=limiter)
    query = text_query('hello', sender_id=2)

    async with runtime_instance.admit(query) as dropped:
        assert dropped == 'trigger.access-control'

    limiter.require_access.assert_not_awaited()
    limiter.release_access.assert_not_awaited()


@pytest.mark.asyncio
async def test_admit_releases_rate_limit_after_filter_rejection():
    policy = schema.neutral_policy()
    policy['safety']['rate-limit']['enabled'] = True
    policy['safety']['content-filter']['check-sensitive-words'] = True
    limiter = SimpleNamespace(require_access=AsyncMock(return_value=True), release_access=AsyncMock())
    runtime_instance = MessagePolicyRuntime(SimpleNamespace(logger=Mock()), policy, rate_limiter=limiter)
    blocked = SimpleNamespace(
        name='ban-word-filter',
        enable_stages={filter_entities.EnableStage.PRE},
        process=AsyncMock(
            return_value=filter_entities.FilterResult(
                level=filter_entities.ResultLevel.BLOCK,
                replacement='blocked',
                user_notice='not allowed',
                console_notice='blocked by policy',
            )
        ),
    )
    runtime_instance.filter_chain = [blocked]
    query = text_query('secret')

    async with runtime_instance.admit(query) as dropped:
        assert dropped == 'safety.content-filter'

    assert query._policy_drop_notice == 'not allowed'
    limiter.require_access.assert_awaited_once()
    limiter.release_access.assert_awaited_once()


@pytest.mark.asyncio
async def test_filter_verdicts_report_rewritten_only_when_text_changes():
    runtime_instance = runtime()
    passthrough = SimpleNamespace(
        name='passthrough',
        enable_stages={filter_entities.EnableStage.PRE, filter_entities.EnableStage.POST},
        process=AsyncMock(
            return_value=filter_entities.FilterResult(
                level=filter_entities.ResultLevel.PASS,
                replacement='fixture',
                user_notice='',
                console_notice='',
            )
        ),
    )
    runtime_instance.filter_chain = [passthrough]
    query = text_query('fixture')

    assert await runtime_instance.filter_inbound(query, 'fixture') == FilterVerdict(
        allowed=True, text='fixture', rewritten=False
    )
    assert await runtime_instance.filter_outbound(query, 'fixture') == FilterVerdict(
        allowed=True, text='fixture', rewritten=False
    )
    assert await runtime_instance.filter_outbound(query, '  fixture  ') == FilterVerdict(
        allowed=True, text='fixture', rewritten=True
    )


@pytest.mark.asyncio
async def test_filter_outbound_blocks_and_records_policy_action():
    runtime_instance = runtime()
    blocked = SimpleNamespace(
        name='content-ignore',
        enable_stages={filter_entities.EnableStage.POST},
        process=AsyncMock(
            return_value=filter_entities.FilterResult(
                level=filter_entities.ResultLevel.BLOCK,
                replacement='blocked',
                user_notice='hidden',
                console_notice='blocked',
            )
        ),
    )
    runtime_instance.filter_chain = [blocked]

    query = text_query('reply')
    verdict = await runtime_instance.filter_outbound(query, 'reply')

    assert verdict.allowed is False
    assert verdict.user_notice == 'hidden'


@pytest.mark.asyncio
async def test_record_output_observes_actions_and_records_ingress_event(monkeypatch):
    monitoring = SimpleNamespace(record_policy_event=AsyncMock())
    app = SimpleNamespace(logger=Mock(), monitoring_service=monitoring)
    runtime_instance = MessagePolicyRuntime(app, schema.neutral_policy(), bot_uuid='bot-1', route_id='route-1')
    query = text_query('reply')
    object.__setattr__(query, '_policy_ingress_id', 'ingress-1')
    object.__setattr__(query, '_policy_route', {'id': 'route-1', 'policy': {'safety': {'content-filter': {}}}})
    observed = Mock()
    monkeypatch.setattr('langbot.pkg.telemetry.message_policy.observe', observed)

    await runtime_instance.record_output(query, [{'kind': 'delay', 'ms': 10}, {'kind': 'outbound_block'}])

    assert observed.call_count == 3
    monitoring.record_policy_event.assert_awaited_once_with(
        query._execution_context,
        'ingress-1',
        {'type': 'output', 'actions': [{'kind': 'delay', 'ms': 10}, {'kind': 'outbound_block'}]},
    )


@pytest.mark.asyncio
async def test_record_output_logs_monitoring_failures(monkeypatch):
    monitoring = SimpleNamespace(record_policy_event=AsyncMock(side_effect=RuntimeError('store down')))
    app = SimpleNamespace(logger=Mock(), monitoring_service=monitoring)
    runtime_instance = MessagePolicyRuntime(app, schema.neutral_policy())
    query = text_query('reply')
    object.__setattr__(query, '_policy_ingress_id', 'ingress-1')
    monkeypatch.setattr('langbot.pkg.telemetry.message_policy.observe', Mock())

    await runtime_instance.record_output(query, [{'kind': 'delay', 'ms': 10}])

    app.logger.warning.assert_called_once()


def _reply_query(*, streaming=False, final=False):
    query = text_query('answer')
    query.resp_message_chain = [query.message_chain]
    query.resp_messages = (
        [provider_message.MessageChunk(role='assistant', content='answer', all_content='answer', is_final=final)]
        if streaming
        else []
    )
    query.adapter.is_stream_output_supported = AsyncMock(return_value=streaming)
    query.adapter.reply_message = AsyncMock()
    query.adapter.reply_message_chunk = AsyncMock()
    return query


@pytest.mark.asyncio
async def test_send_reply_non_streaming_failure_is_re_raised(monkeypatch):
    runtime_instance = runtime()
    runtime_instance.wait_force_delay = AsyncMock(return_value=0)
    runtime_instance.finish_output = AsyncMock()
    query = _reply_query()
    query.adapter.reply_message.side_effect = RuntimeError('send failed')
    monkeypatch.setattr(plugin_diagnostics, 'notify_response_delivery_failure', AsyncMock())
    monkeypatch.setattr(plugin_diagnostics, 'clear_response_source', Mock())

    with pytest.raises(RuntimeError, match='send failed'):
        await runtime_instance.send_reply(query)


@pytest.mark.asyncio
async def test_send_reply_streaming_non_final_failure_continues(monkeypatch):
    runtime_instance = runtime()
    runtime_instance.wait_force_delay = AsyncMock(return_value=0)
    runtime_instance.finish_output = AsyncMock()
    query = _reply_query(streaming=True, final=False)
    query.adapter.reply_message_chunk.side_effect = RuntimeError('chunk failed')
    monkeypatch.setattr(plugin_diagnostics, 'notify_response_delivery_failure', AsyncMock())
    monkeypatch.setattr(plugin_diagnostics, 'clear_response_source', Mock())

    await runtime_instance.send_reply(query)

    query.adapter.reply_message.assert_not_awaited()
    runtime_instance.ap.logger.warning.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('fallback_fails', [False, True])
async def test_send_reply_final_stream_chunk_falls_back_to_non_streaming(monkeypatch, fallback_fails):
    runtime_instance = runtime()
    runtime_instance.wait_force_delay = AsyncMock(return_value=0)
    runtime_instance.finish_output = AsyncMock()
    query = _reply_query(streaming=True, final=True)
    query.adapter.reply_message_chunk.side_effect = RuntimeError('chunk failed')
    if fallback_fails:
        query.adapter.reply_message.side_effect = RuntimeError('fallback failed')
    monkeypatch.setattr(plugin_diagnostics, 'notify_response_delivery_failure', AsyncMock())
    monkeypatch.setattr(plugin_diagnostics, 'clear_response_source', Mock())

    await runtime_instance.send_reply(query)

    query.adapter.reply_message.assert_awaited_once()
    if fallback_fails:
        assert runtime_instance.ap.logger.warning.call_count == 2


@pytest.mark.asyncio
async def test_send_notice_after_stream_chunk_updates_the_stream():
    runtime_instance = runtime()
    query = _reply_query(streaming=True, final=False)
    notice = runtime_instance.build_notice(query.message_event, 'failed')

    await runtime_instance.send_notice(query, notice, is_final=True)

    query.adapter.reply_message.assert_not_awaited()
    kwargs = query.adapter.reply_message_chunk.await_args.kwargs
    assert kwargs['bot_message'] is query.resp_messages[-1]
    assert kwargs['is_final'] is True


@pytest.mark.asyncio
async def test_send_notice_after_plugin_reply_chain_uses_plain_reply():
    """A plugin reply chain is not a stream message; adapters read tool_calls from it and crash."""
    from langbot.pkg.platform.sources.websocket_adapter import WebSocketAdapter

    runtime_instance = runtime()
    query = _reply_query(streaming=True)
    query.resp_messages = [query.message_chain]
    # The real adapter method, so a regression fails the way production did.
    adapter = Mock(_get_message_context=AsyncMock(return_value=('pipe-1', 'session-1')))

    async def real_chunk_reply(**kwargs):
        return await WebSocketAdapter.reply_message_chunk(adapter, **kwargs)

    query.adapter.reply_message_chunk = AsyncMock(side_effect=real_chunk_reply)
    notice = runtime_instance.build_notice(query.message_event, 'failed')

    await runtime_instance.send_notice(query, notice, reply_options={'error': {'code': 'x'}})

    query.adapter.reply_message_chunk.assert_not_awaited()
    query.adapter.reply_message.assert_awaited_once()
    assert query.adapter.reply_message.await_args.kwargs['error'] == {'code': 'x'}


@pytest.mark.asyncio
async def test_initialize_long_text_rejects_unknown_strategy_and_falls_back_without_font():
    runtime_instance = runtime()
    runtime_instance.policy['output']['long-text-processing']['strategy'] = 'unknown'
    with pytest.raises(ValueError, match='Long message processing strategy not found'):
        await runtime_instance._initialize_long_text()

    runtime_instance.policy['output']['long-text-processing'].update(
        {'strategy': 'image', 'font-path': '/missing/font'}
    )
    await runtime_instance._initialize_long_text()
    assert runtime_instance.policy['output']['long-text-processing']['strategy'] == 'forward'


@pytest.mark.asyncio
async def test_group_rule_match_rewrites_message_chain():
    runtime_instance = runtime()
    runtime_instance.policy['trigger']['group-respond-rules']['enabled'] = True
    replacement = text_query('rewritten').message_chain
    matcher = SimpleNamespace(match=AsyncMock(return_value=SimpleNamespace(matching=True, replacement=replacement)))
    runtime_instance.rule_matchers = [matcher]
    query = group_text_query('original')

    assert await runtime_instance.match_group_rules(query) is True
    assert str(query.message_chain) == 'rewritten'
    matcher.match.assert_awaited_once()
