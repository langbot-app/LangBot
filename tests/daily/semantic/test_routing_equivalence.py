"""Patching one Chat route and resaving all bindings must deliver the same requests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from hypothesis import example, given, strategies as st
import pytest
from langbot_plugin.api.definition.abstract.platform.adapter import AbstractMessagePlatformAdapter

from langbot.pkg.pipeline.aggregator import MessageAggregator
from langbot.pkg.pipeline.pool import QueryPool
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_workspace_chats import _change, _chats, _route
from tests.unit_tests.platform.test_bot_command_routing import make_bot, make_message_event

pytestmark = pytest.mark.daily_semantic


async def _deliver(ap, context, bot_id, text):
    """Follow a real incoming event through the aggregator, queue and Chat up to stage execution."""
    bot = make_bot()
    bot.ap = ap
    bot.execution_context = context
    bot.workspace_uuid = context.workspace_uuid
    bot.bot_entity = SimpleNamespace(**await ap.bot_service.get_bot(context, bot_id))
    ap.query_pool = QueryPool()
    ap.msg_aggregator = MessageAggregator(ap)
    event = make_message_event(text).model_copy(
        update={'instance_uuid': 'local', 'workspace_uuid': context.workspace_uuid, 'bot_uuid': bot_id}
    )
    adapter = Mock(spec=AbstractMessagePlatformAdapter, get_launcher_id=lambda _: None)
    await bot._dispatch_eba_event_to_processor(event, adapter)
    assert len(ap.query_pool.queries) == 1, (bot_id, text)
    (request,) = ap.query_pool.queries
    assert request.variables['_routed_by_rule']
    assert (request.bot_uuid, request.workspace_uuid) == (bot_id, context.workspace_uuid)
    runtime = await ap.pipeline_mgr.get_pipeline_by_uuid(context, request.pipeline_uuid)
    assert runtime is not None
    with patch.object(runtime, 'process_query', new_callable=AsyncMock) as stage:
        await runtime.run(request)
        stage.assert_awaited_once_with(request)
    assert await ap.query_pool.remove_query(request)
    variables = request.variables
    return (
        request.pipeline_uuid,
        variables['_message_route_id'],
        variables['_pipeline_bound_plugins'],
        variables['_pipeline_bound_mcp_servers'],
        variables['_pipeline_allow_reminders'],
    )


@pytest.mark.contract('semantic_routing_equivalence')
@semantic_examples
@given(
    keyword=st.sampled_from(['order', '退货', 'a_b']),
    plugins=st.lists(st.sampled_from(['ticket', 'order', 'manual']), unique=True),
    reminders=st.booleans(),
    rewrite_first=st.booleans(),
)
@example(keyword='退货', plugins=[], reminders=False, rewrite_first=True)
async def test_retargeting_one_route_matches_full_save_and_preserves_fallback(
    keyword, plugins, reminders, rewrite_first
):
    async with _chats(bot_count=2) as (ap, contexts):
        ctx = contexts['shop']
        source = 'chat-shop'
        target = await ap.pipeline_service.copy_pipeline(ctx, source)
        await _change(ap, ctx, target, (plugins, ['new'], reminders), '0')
        (route,) = _route(source)
        filtered = dict(
            route,
            id='special',
            priority=1,
            filters=[{'field': 'message_text', 'operator': 'starts_with', 'value': keyword}],
        )
        ids = ['shop-0', 'shop-1']
        for bot_id in ids:
            await ap.bot_service.update_bot(ctx, bot_id, {'event_bindings': [route, filtered]})
        full, single = ids if rewrite_first else ids[::-1]
        saved = (await ap.bot_service.get_bot(ctx, single))['event_bindings']
        await ap.bot_service.bind_event_route(ctx, single, saved[1], 'pipeline', target)
        await ap.bot_service.update_bot(ctx, full, {'event_bindings': [route, dict(filtered, target_uuid=target)]})
        expected = (target, 'special', [f'local/{key}' for key in plugins], ['new'], reminders)
        fallback = (source, 'messages', ['local/shop'], ['shop'], True)
        for text, wanted in ((keyword + ' 42', expected), ('other ' + keyword, fallback)):
            left = await _deliver(ap, ctx, single, text)
            right = await _deliver(ap, ctx, full, text)
            assert left == right == wanted
