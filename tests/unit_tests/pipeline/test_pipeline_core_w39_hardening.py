from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from tests.factories import text_query

import langbot_plugin.api.entities.builtin.platform.message as platform_message
import langbot_plugin.api.entities.builtin.provider.session as provider_session

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.pipeline.controller import Controller
from langbot.pkg.pipeline.longtext.longtext import LongTextProcessStage
from langbot.pkg.pipeline.longtext.strategies import image
from langbot.pkg.pipeline.longtext.strategies.image import Text2ImageStrategy
from langbot.pkg.pipeline.pool import QueryPool
from langbot.pkg.pipeline.process.handlers.chat import ChatMessageHandler
from langbot.pkg.pipeline.wrapper.wrapper import ResponseWrapper


def _query_scope(query_uuid: str = 'query-1') -> ExecutionContext:
    return ExecutionContext(
        instance_uuid='instance-1',
        workspace_uuid='workspace-1',
        placement_generation=1,
        query_uuid=query_uuid,
    )


def _registered_query(query_uuid: str = 'query-1'):
    context = _query_scope(query_uuid)
    query = SimpleNamespace(
        query_id=1,
        query_uuid=query_uuid,
        bot_uuid='bot-1',
        pipeline_uuid=None,
        _execution_context=context,
    )
    return query, context


@pytest.mark.asyncio
async def test_registered_query_is_not_queued_twice():
    pool = QueryPool()
    query, context = _registered_query()
    pool.cached_queries[(context.workspace_uuid, query.query_uuid)] = query

    await pool.enqueue_registered(query)
    await pool.enqueue_registered(query)

    assert pool.queries == [query]


@pytest.mark.asyncio
async def test_remove_query_notifies_waiting_consumers():
    pool = QueryPool()
    query, context = _registered_query()
    pool.cached_queries[(context.workspace_uuid, query.query_uuid)] = query
    pool.queries.append(query)
    pool.active_query_count_by_workspace[context.workspace_uuid] = 1
    notified = Mock()
    pool.condition.notify_all = notified

    assert await pool.remove_query(query) is True
    notified.assert_called_once_with()


@pytest.mark.asyncio
async def test_controller_releases_session_slot_when_queue_claim_fails():
    controller = object.__new__(Controller)
    pool = SimpleNamespace(mark_query_running_locked=Mock(side_effect=RuntimeError('stale queue entry')))
    controller.ap = SimpleNamespace(query_pool=pool)
    session = SimpleNamespace(_semaphore=asyncio.Semaphore(1))
    claim_query = getattr(controller, '_claim_query_locked', None)
    assert claim_query is not None

    with pytest.raises(RuntimeError, match='stale queue entry'):
        await claim_query(SimpleNamespace(), session)

    assert session._semaphore._value == 1


@pytest.mark.asyncio
async def test_response_wrapper_skips_queries_without_responses():
    stage = ResponseWrapper(Mock())
    query = text_query('hello')
    query.resp_messages = []
    query.resp_message_chain = []

    results = [result async for result in stage.process(query, 'ResponseWrapper')]

    assert len(results) == 1
    assert results[0].new_query is query


@pytest.mark.asyncio
async def test_response_wrapper_defaults_missing_track_function_config():
    app = Mock()
    app.sess_mgr.get_session = AsyncMock(
        return_value=provider_session.Session(
            launcher_type=provider_session.LauncherTypes.PERSON,
            launcher_id=1,
            sender_id=1,
            use_prompt_name='default',
            using_conversation=None,
            conversations=[],
        )
    )
    event_context = Mock()
    event_context.is_prevented_default.return_value = False
    event_context.event.reply_message_chain = None
    app.plugin_connector.emit_event = AsyncMock(return_value=event_context)
    stage = ResponseWrapper(app)
    assistant_response = Mock(
        role='assistant',
        content='working',
        tool_calls=[SimpleNamespace(function=SimpleNamespace(name='lookup'))],
    )
    assistant_response.get_content_platform_message_chain.return_value = platform_message.MessageChain(
        [platform_message.Plain(text='working')]
    )
    query = text_query('hello')
    query.resp_messages = [assistant_response]
    query.resp_message_chain = []
    query.pipeline_config = {}

    results = [result async for result in stage.process(query, 'ResponseWrapper')]

    assert len(results) == 1
    assert str(query.resp_message_chain[0]) == 'working'


@pytest.mark.asyncio
async def test_longtext_skips_empty_and_malformed_response_chains():
    app = SimpleNamespace(logger=Mock(), message_policy_mgr=SimpleNamespace(for_query=AsyncMock()))
    stage = LongTextProcessStage(app)
    query = text_query('hello')
    query.resp_message_chain = [platform_message.MessageChain([])]

    result = await stage.process(query, 'LongTextProcessStage')

    assert result.new_query is query
    app.message_policy_mgr.for_query.assert_not_awaited()

    query.resp_message_chain = [object()]
    result = await stage.process(query, 'LongTextProcessStage')

    assert result.new_query is query
    app.message_policy_mgr.for_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_image_render_failure_falls_back_without_leaking_exception(monkeypatch):
    app = Mock()
    strategy = Text2ImageStrategy(app)
    query = SimpleNamespace(adapter=SimpleNamespace(bot_account_id='bot-1'))

    def fail_render(*args, **kwargs):
        raise OSError('/private/font-secret-path.ttf')

    monkeypatch.setattr(strategy, 'text_to_image', fail_render)
    monkeypatch.setattr(image.os.path, 'exists', lambda path: True)
    monkeypatch.setattr(image.os, 'remove', Mock(side_effect=OSError('cleanup failed')))

    components = await strategy.process('text', query)

    assert len(components) == 1
    assert isinstance(components[0], platform_message.Forward)
    app.logger.warning.assert_called_once_with('Text-to-image rendering failed; using forward message')


def test_chat_handler_uses_safe_default_for_malformed_pipeline_config():
    handler = ChatMessageHandler(Mock())
    strategy = getattr(handler, '_exception_handling_strategy', None)
    assert strategy is not None

    assert strategy(SimpleNamespace(pipeline_config={'output': []})) == 'show-hint'
    assert strategy(SimpleNamespace(pipeline_config=None)) == 'show-hint'
