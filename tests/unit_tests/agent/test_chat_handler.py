"""Chat delivery, steering and failure notices through real SDK queries and stage results."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk
from langbot_plugin.api.entities.context import EventContext

from langbot.pkg.agent.runner.errors import (
    RunnerNotFoundError,
    RunnerNotSelectedError,
    RunnerExecutionError,
    RunnerNotAuthorizedError,
)


class MockAgentRunOrchestrator:
    """Mock AgentRunOrchestrator for testing."""

    def __init__(self, chunks=None, error=None):
        self._chunks = chunks or []
        self._error = error

    async def run_from_query(self, query):
        """Async generator that yields chunks or raises error."""
        if self._error:
            raise self._error
        for chunk in self._chunks:
            yield chunk

    async def try_claim_steering_from_query(self, query):
        return False

    def resolve_runner_id_for_telemetry(self, query):
        return 'plugin:langbot-team/LocalAgent/default'


class SteeringRunnerNotFoundOrchestrator(MockAgentRunOrchestrator):
    async def try_claim_steering_from_query(self, query):
        raise RunnerNotFoundError('plugin:langbot-team/LocalAgent/default')


class SteeringClaimedOrchestrator(MockAgentRunOrchestrator):
    def __init__(self):
        super().__init__()
        self.run_called = False

    async def try_claim_steering_from_query(self, query):
        return True

    async def run_from_query(self, query):
        self.run_called = True
        if False:
            yield None


class SteeringUnexpectedErrorOrchestrator(MockAgentRunOrchestrator):
    async def try_claim_steering_from_query(self, query):
        raise RuntimeError('steering lookup failed')


class PluginConnector:
    reply_chain = None

    async def emit_event(self, event, bound_plugins):
        context = EventContext(event_name=event.event_name, event=event)
        if self.reply_chain is not None:
            context.prevent_default()
            context.event.reply_message_chain = self.reply_chain
        return context


class MockApplication:
    def __init__(self, orchestrator=None):
        self.agent_run_orchestrator = orchestrator or MockAgentRunOrchestrator()
        self.logger = logging.getLogger(__name__)
        self.plugin_connector = PluginConnector()
        self.survey = None


def make_handler_query(text, *, streaming=True):
    """Build SDK input entities; only the adapter and orchestration are fakes."""
    from tests.factories import text_query
    from langbot_plugin.api.entities.builtin.provider.prompt import Prompt
    from langbot_plugin.api.entities.builtin.provider.session import Conversation, Session

    query = text_query(text)
    query.user_message = Message(role='user', content=text)
    query.adapter.is_stream_output_supported = AsyncMock(return_value=streaming)
    query.adapter.create_message_card = AsyncMock()
    query.session = Session(
        launcher_type=query.launcher_type,
        launcher_id=query.launcher_id,
        using_conversation=Conversation(
            prompt=Prompt(name='test', messages=[]),
            messages=[],
            pipeline_uuid=query.pipeline_uuid,
            bot_uuid=query.bot_uuid,
        ),
    )
    return query


async def handle_once(app, query):
    from langbot.pkg.pipeline.process.handlers.chat import ChatMessageHandler

    handler = ChatMessageHandler(app)
    (result,) = [result async for result in handler.handle(query)]
    assert result.new_query is query
    return result


class TestChatHandlerAsyncBehavior:
    """Real async tests for ChatMessageHandler.handle() with mocked orchestrator."""

    @pytest.mark.asyncio
    async def test_interleaved_streams_keep_response_ids_and_messages_isolated(self):
        """Two turns on one handler must never update each other's response card."""
        from langbot.pkg.pipeline.process.handlers.chat import ChatMessageHandler
        from langbot.pkg.pipeline import entities

        class InterleavedOrchestrator(MockAgentRunOrchestrator):
            async def run_from_query(self, query):
                text = query.user_message.content
                yield MessageChunk(role='assistant', content=f'{text}: par', all_content=f'{text}: par')
                yield MessageChunk(role='assistant', content='tial', all_content=f'{text}: partial')
                yield Message(role='assistant', content=f'{text}: completed')

        handler = ChatMessageHandler(MockApplication(orchestrator=InterleavedOrchestrator()))
        queries = [make_handler_query('first'), make_handler_query('second')]
        streams = [handler.handle(query) for query in queries]
        observed = [[], []]
        saved_messages = [None, None]

        try:
            for index in [0, 1, 0, 1, 0, 1]:
                result = await anext(streams[index])
                assert result.result_type == entities.ResultType.CONTINUE
                assert result.new_query is queries[index]
                assert len(queries[index].resp_messages) == 1
                current = queries[index].resp_messages[0]
                assert isinstance(current, MessageChunk)
                observed[index].append((current.content, current.is_final, current.resp_message_id))
                saved_messages[index] = current.model_dump()

                other = 1 - index
                if saved_messages[other] is not None:
                    assert [message.model_dump() for message in queries[other].resp_messages] == [saved_messages[other]]

            for stream in streams:
                with pytest.raises(StopAsyncIteration):
                    await anext(stream)
        finally:
            for stream in streams:
                await stream.aclose()

        first_id, second_id = (messages[0][2] for messages in observed)
        assert first_id and second_id and first_id != second_id
        assert observed == [
            [
                ('first: par', False, first_id),
                ('first: partial', False, first_id),
                ('first: completed', True, first_id),
            ],
            [
                ('second: par', False, second_id),
                ('second: partial', False, second_id),
                ('second: completed', True, second_id),
            ],
        ]
        for query, response_id in zip(queries, [first_id, second_id]):
            query.adapter.create_message_card.assert_awaited_once_with(response_id, query.message_event)

    @pytest.mark.asyncio
    async def test_non_streaming_keeps_prior_and_runner_messages_and_yields_once(self):
        """Non-streaming delivery preserves earlier messages and exposes only the completed turn."""
        from langbot.pkg.pipeline.process.handlers.chat import ChatMessageHandler
        from langbot.pkg.pipeline import entities

        prior = Message(role='assistant', content='earlier reply', resp_message_id='earlier-id')
        prior_snapshot = prior.model_dump()
        chunks = [
            MessageChunk(role='assistant', content='working'),
            Message(role='assistant', content='completed'),
        ]
        handler = ChatMessageHandler(MockApplication(orchestrator=MockAgentRunOrchestrator(chunks=chunks)))
        query = make_handler_query('question', streaming=False)
        query.resp_messages = [prior]
        observed = []

        async for result in handler.handle(query):
            assert result.result_type == entities.ResultType.CONTINUE
            assert result.new_query is query
            observed.append([message.content for message in result.new_query.resp_messages])

        assert observed == [['earlier reply', 'working', 'completed']]
        assert query.resp_messages == [prior, *chunks]
        assert prior.model_dump() == prior_snapshot
        assert chunks[0].resp_message_id
        assert chunks[0].resp_message_id == chunks[1].resp_message_id
        assert chunks[0].resp_message_id != prior.resp_message_id
        query.adapter.create_message_card.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_non_streaming_sends_each_completed_message(self):
        """Progress messages a runner completes before its answer each reach the platform."""
        from langbot.pkg.pipeline.process.handlers.chat import ChatMessageHandler
        from langbot.pkg.pipeline import entities

        results = [
            Message(role='assistant', content='submitted'),
            Message(role='assistant', content='started'),
            MessageChunk(role='assistant', content='ans'),
            Message(role='assistant', content='answer'),
        ]
        handler = ChatMessageHandler(MockApplication(orchestrator=MockAgentRunOrchestrator(chunks=results)))
        query = make_handler_query('question', streaming=False)
        sent = []

        async for result in handler.handle(query):
            assert result.result_type == entities.ResultType.CONTINUE
            sent.append(result.new_query.resp_messages[-1].content)

        assert sent == ['submitted', 'started', 'answer']
        assert query.resp_messages == results
        ids = [message.resp_message_id for message in results]
        assert len({ids[0], ids[1], ids[3]}) == 3
        assert ids[2] == ids[3]
        query.adapter.create_message_card.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_non_streaming_keeps_tool_rounds_and_deltas_aggregated(self):
        """Tool-call rounds and trailing deltas never become extra bot messages."""
        from langbot.pkg.pipeline.process.handlers.chat import ChatMessageHandler
        from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, ToolCall

        tool_round = Message(
            role='assistant',
            content='',
            tool_calls=[ToolCall(id='c1', type='function', function=FunctionCall(name='search', arguments='{}'))],
        )
        results = [
            tool_round,
            MessageChunk(role='assistant', content='par'),
            MessageChunk(role='assistant', content='tial'),
        ]
        handler = ChatMessageHandler(MockApplication(orchestrator=MockAgentRunOrchestrator(chunks=results)))
        query = make_handler_query('question', streaming=False)

        sent = [result.new_query.resp_messages[-1].content async for result in handler.handle(query)]

        assert sent == ['tial']
        assert query.resp_messages == results

    @pytest.mark.asyncio
    async def test_agent_turn_recreates_conversation_if_tool_resets_it(self):
        """A tool reset leaves a fresh conversation for legacy readers, without mirroring runner history."""
        from langbot.pkg.pipeline import entities
        from langbot.pkg.provider.session.sessionmgr import SessionManager

        class ResetConversationOrchestrator(MockAgentRunOrchestrator):
            async def run_from_query(self, query):
                query.session.using_conversation = None
                yield Message(role='assistant', content='Tool response')

        app = MockApplication(ResetConversationOrchestrator())
        app.instance_config = SimpleNamespace(data={'concurrency': {'session': 1}})
        app.sess_mgr = SessionManager(app)
        query = make_handler_query('question', streaming=False)
        query.session = await app.sess_mgr.get_session(query)
        previous = await app.sess_mgr.get_conversation(query, query.session, [], query.pipeline_uuid, query.bot_uuid)

        result = await handle_once(app, query)

        assert result.result_type == entities.ResultType.CONTINUE
        assert [msg.content for msg in query.resp_messages] == ['Tool response']
        current = query.session.using_conversation
        assert current is not previous
        assert current.pipeline_uuid == query.pipeline_uuid
        assert current.bot_uuid == query.bot_uuid
        assert current.messages == []

    @pytest.mark.asyncio
    async def test_runner_not_found_error(self):
        from langbot.pkg.pipeline import entities
        from tests.unit_tests.telemetry.test_pipeline_lane import CONTEXT, FakeManager, build_pipeline, get_modules

        failure = RunnerNotFoundError('plugin:notexist/unknown/default', 'Plugin dependency installation failed')
        app = MockApplication(MockAgentRunOrchestrator(error=failure))
        query = make_handler_query('question', streaming=False)
        result = await handle_once(app, query)
        assert result.result_type == entities.ResultType.INTERRUPT
        assert 'not found' in result.user_notice
        assert 'plugin:notexist/unknown/default' in result.user_notice
        assert result.error_notice == str(failure)

        pipelinemgr, execution = get_modules()
        counters = execution.ExecutionCounters(FakeManager())
        app.telemetry = SimpleNamespace(execution=counters)
        pipeline = build_pipeline(pipelinemgr, app)
        with execution.ingress(app, 'completed', CONTEXT, execution_id='missing-runner'):
            pipeline._record_lane_failure(query, result.error_notice)
        chain = next(row for row in counters.records if row['event_type'] == 'execution_chain')
        assert chain['outcome'] == 'failed'
        assert chain['error'] == str(failure)

    @pytest.mark.asyncio
    async def test_runner_not_found_during_steering_falls_back_to_normal_run(self):
        """A transient registry miss during steering must not drop the message."""
        from langbot.pkg.pipeline import entities

        orchestrator = SteeringRunnerNotFoundOrchestrator(chunks=[Message(role='assistant', content='ok')])
        query = make_handler_query('question', streaming=False)
        result = await handle_once(MockApplication(orchestrator), query)
        assert result.result_type == entities.ResultType.CONTINUE
        assert [message.content for message in query.resp_messages] == ['ok']

    @pytest.mark.asyncio
    async def test_runner_missing_for_steering_and_run_reports_runner_not_found(self):
        from langbot.pkg.pipeline import entities

        orchestrator = SteeringRunnerNotFoundOrchestrator(
            error=RunnerNotFoundError('plugin:langbot-team/LocalAgent/default')
        )
        result = await handle_once(MockApplication(orchestrator), make_handler_query('question', streaming=False))
        assert result.result_type == entities.ResultType.INTERRUPT
        assert 'not found' in result.user_notice

    @pytest.mark.asyncio
    @pytest.mark.parametrize('locale', ['en_US', 'zh_Hans'])
    async def test_unselected_runner_notice_points_to_the_chat_not_plugins(self, locale):
        from langbot.pkg import i18n
        from langbot.pkg.pipeline import entities

        error = RunnerNotSelectedError("no runner selected; choose a Runner in this pipeline's AI settings")
        app = MockApplication(MockAgentRunOrchestrator(error=error))
        token = i18n.language.set(locale)
        try:
            result = await handle_once(app, make_handler_query('question', streaming=False))
        finally:
            i18n.language.reset(token)

        assert result.result_type == entities.ResultType.INTERRUPT
        notice = result.user_notice
        expected = {'en_US': 'choose a Runner in the AI tab', 'zh_Hans': '在「AI 能力」里选择一个运行器'}
        assert expected[locale] in notice
        assert 'no runner selected' not in notice
        assert 'Plugins' not in notice and '插件' not in notice
        # Monitoring and the docs search still see the original diagnostic text.
        assert 'Agent runner not found: no runner selected' in result.error_notice

    @pytest.mark.asyncio
    async def test_successful_steering_interrupts_normal_run(self):
        """A claimed steering message must not start a duplicate runner turn."""
        from langbot.pkg.pipeline import entities

        orchestrator = SteeringClaimedOrchestrator()
        result = await handle_once(MockApplication(orchestrator), make_handler_query('question', streaming=False))
        assert result.result_type == entities.ResultType.INTERRUPT
        assert orchestrator.run_called is False

    @pytest.mark.asyncio
    async def test_unexpected_steering_error_uses_normal_error_handling(self):
        from langbot.pkg.pipeline import entities

        app = MockApplication(SteeringUnexpectedErrorOrchestrator())
        result = await handle_once(app, make_handler_query('question', streaming=False))
        assert result.result_type == entities.ResultType.INTERRUPT
        assert 'Request failed' in result.user_notice
        assert 'steering lookup failed' in result.error_notice

    @pytest.mark.asyncio
    async def test_runner_not_authorized_error(self):
        from langbot.pkg.pipeline import entities

        error = RunnerNotAuthorizedError('plugin:langbot-team/LocalAgent/default', ['other/plugin'])
        app = MockApplication(MockAgentRunOrchestrator(error=error))
        result = await handle_once(app, make_handler_query('question', streaming=False))
        assert result.result_type == entities.ResultType.INTERRUPT
        assert 'not authorized' in result.user_notice
        assert 'other/plugin' not in result.user_notice
        assert 'other/plugin' in result.error_notice

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('retryable', 'detail', 'notice'),
        [(True, 'Upstream timeout', 'temporarily unavailable'), (False, 'Configuration error', 'Chat failed.')],
    )
    async def test_runner_execution_error_notice(self, retryable, detail, notice):
        from langbot.pkg.pipeline import entities

        error = RunnerExecutionError('plugin:langbot-team/LocalAgent/default', detail, retryable=retryable)
        query = make_handler_query('question', streaming=False)
        query.pipeline_config['output']['misc']['failure-hint'] = 'Chat failed.'
        result = await handle_once(MockApplication(MockAgentRunOrchestrator(error=error)), query)
        assert result.result_type == entities.ResultType.INTERRUPT
        assert notice in result.user_notice
        assert detail in result.error_notice

    @pytest.mark.asyncio
    async def test_prevented_default_with_reply(self):
        from langbot.pkg.pipeline import entities
        from tests.factories import text_chain

        reply_chain = text_chain('Reply from plugin')
        app = MockApplication()
        app.plugin_connector.reply_chain = reply_chain
        query = make_handler_query('question', streaming=False)
        result = await handle_once(app, query)
        assert result.result_type == entities.ResultType.CONTINUE
        assert query.resp_messages == [reply_chain]
