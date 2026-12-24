"""The streaming card opens before the Runner starts and is always closed (#3461)."""

from __future__ import annotations

import asyncio

import pytest
from unittest.mock import AsyncMock

from langbot.pkg.agent.runner.errors import RunnerExecutionError
from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk

from tests.unit_tests.agent.test_chat_handler import MockAgentRunOrchestrator, MockApplication, make_handler_query


def _handler(orchestrator):
    from langbot.pkg.pipeline.process.handlers.chat import ChatMessageHandler

    return ChatMessageHandler(MockApplication(orchestrator=orchestrator))


def _query(strategy='show-hint'):
    query = make_handler_query('hi')
    query.adapter.reply_message_chunk = AsyncMock()
    query.pipeline_config = {
        'ai': {'runner': {'id': 'plugin:langbot-team/LocalAgent/default'}, 'runner_config': {}},
        'output': {'misc': {'exception-handling': strategy, 'failure-hint': 'Request failed.'}},
    }
    return query


class GatedOrchestrator(MockAgentRunOrchestrator):
    """A slow Runner: nothing is produced until the test releases it."""

    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run_from_query(self, query):
        self.started.set()
        await self.release.wait()
        yield Message(role='assistant', content='done')


class FailingOrchestrator(MockAgentRunOrchestrator):
    async def run_from_query(self, query):
        raise RunnerExecutionError('plugin:langbot-team/LocalAgent/default', 'boom', retryable=False)
        if False:
            yield None


@pytest.mark.asyncio
async def test_card_is_created_before_the_first_runner_chunk():
    orchestrator = GatedOrchestrator()
    query = _query()
    stream = _handler(orchestrator).handle(query)
    pending = asyncio.ensure_future(anext(stream))
    try:
        await asyncio.wait_for(orchestrator.started.wait(), 1)
        query.adapter.create_message_card.assert_awaited_once()
        card_id = query.adapter.create_message_card.await_args.args[0]

        orchestrator.release.set()
        await asyncio.wait_for(pending, 1)
        assert query.resp_messages[-1].resp_message_id == card_id
        assert query.resp_messages[-1].is_final is True
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    finally:
        await stream.aclose()

    query.adapter.create_message_card.assert_awaited_once()
    query.adapter.reply_message_chunk.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_without_output_closes_the_card():
    query = _query()
    results = [r async for r in _handler(MockAgentRunOrchestrator(chunks=[])).handle(query)]

    assert results == []
    card_id = query.adapter.create_message_card.await_args.args[0]
    query.adapter.reply_message_chunk.assert_awaited_once()
    kwargs = query.adapter.reply_message_chunk.await_args.kwargs
    assert kwargs['is_final'] is True
    assert kwargs['bot_message'].resp_message_id == card_id
    assert kwargs['bot_message'].is_final is True


@pytest.mark.asyncio
async def test_failure_before_output_routes_the_notice_into_the_card():
    from langbot.pkg.pipeline import entities

    query = _query()
    results = [r async for r in _handler(FailingOrchestrator()).handle(query)]

    assert [r.result_type for r in results] == [entities.ResultType.INTERRUPT]
    assert results[0].user_notice
    card_id = query.adapter.create_message_card.await_args.args[0]
    assert isinstance(query.resp_messages[-1], MessageChunk)
    assert query.resp_messages[-1].resp_message_id == card_id
    assert query.resp_messages[-1].is_final is True
    # The notice sender delivers into the card; nothing is sent here.
    query.adapter.reply_message_chunk.assert_not_awaited()


@pytest.mark.asyncio
async def test_hidden_failure_before_output_closes_the_card():
    query = _query(strategy='hide')
    results = [r async for r in _handler(FailingOrchestrator()).handle(query)]

    assert results[0].user_notice is None
    card_id = query.adapter.create_message_card.await_args.args[0]
    kwargs = query.adapter.reply_message_chunk.await_args.kwargs
    assert kwargs['is_final'] is True
    assert kwargs['bot_message'].resp_message_id == card_id


@pytest.mark.asyncio
async def test_non_streaming_adapter_creates_no_card():
    query = _query()
    query.adapter.is_stream_output_supported.return_value = False
    [r async for r in _handler(MockAgentRunOrchestrator(chunks=[])).handle(query)]

    query.adapter.create_message_card.assert_not_awaited()
    query.adapter.reply_message_chunk.assert_not_awaited()
