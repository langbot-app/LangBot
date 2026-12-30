"""
Unit tests for ChatMessageHandler - REAL imports.

Tests the actual ChatMessageHandler class from production code.
Uses tests.utils.import_isolation to break circular import chain safely.
"""

from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, Mock

from tests.factories import FakeApp


# ============== FIXTURE USING IMPORT ISOLATION UTILITY ==============


@pytest.fixture(scope='module')
def mock_circular_import_chain():
    """
    Break circular import chain using isolated_sys_modules.

    Chain: handler → core.app → pipeline.controller → http_controller → groups/plugins → taskmgr

    Uses tests.utils.import_isolation for safe, reversible sys.modules manipulation.
    """
    from tests.utils.import_isolation import (
        isolated_sys_modules,
        make_pipeline_handler_import_mocks,
        get_handler_modules_to_clear,
    )

    mocks = make_pipeline_handler_import_mocks()

    clear = get_handler_modules_to_clear('chat')

    with isolated_sys_modules(mocks=mocks, clear=clear):
        yield


@pytest.fixture
def fake_app():
    """Create FakeApp instance."""
    from langbot_plugin.api.entities.builtin.provider.message import Message

    app = FakeApp()

    class FakeAgentRunOrchestrator:
        runner_class = None

        async def try_claim_steering_from_query(self, query):
            return False

        async def run_from_query(self, query):
            if self.runner_class is None:
                yield Message(role='assistant', content='fake response')
                return

            runner = self.runner_class(app, {})
            async for result in runner.run(query):
                yield result

        def resolve_runner_id_for_telemetry(self, query):
            return 'plugin:langbot-team/LocalAgent/default'

    app.agent_run_orchestrator = FakeAgentRunOrchestrator()
    return app


@pytest.fixture
def mock_event_ctx():
    """Create mock event context."""
    ctx = Mock()
    ctx.is_prevented_default = Mock(return_value=False)
    ctx.event = Mock()
    ctx.event.user_message_alter = None
    ctx.event.reply_message_chain = None
    return ctx


@pytest.fixture
def set_runner(fake_app):
    """Configure the orchestrator test double for one test."""

    def _set_runner(runner_class):
        fake_app.agent_run_orchestrator.runner_class = runner_class

    return _set_runner


@pytest.fixture
def chat_session():
    from langbot_plugin.api.entities.builtin.provider.session import Session, Conversation, LauncherTypes
    from langbot_plugin.api.entities.builtin.provider.prompt import Prompt

    return Session(
        launcher_type=LauncherTypes.PERSON,
        launcher_id=12345,
        sender_id=12345,
        bot_uuid='test-bot-uuid',
        using_conversation=Conversation(
            prompt=Prompt(name='default', messages=[]),
            messages=[],
            pipeline_uuid='test-pipeline-uuid',
            bot_uuid='test-bot-uuid',
        ),
    )


# ============== CACHED LAZY IMPORTS ==============

_chat_handler_module = None
_entities_module = None


def get_chat_handler():
    """Import ChatMessageHandler after circular import chain is mocked."""
    global _chat_handler_module
    if _chat_handler_module is None:
        from importlib import import_module

        _chat_handler_module = import_module('langbot.pkg.pipeline.process.handlers.chat')
    return _chat_handler_module


def get_entities():
    """Import pipeline entities - uses real module."""
    global _entities_module
    if _entities_module is None:
        from importlib import import_module

        _entities_module = import_module('langbot.pkg.pipeline.entities')
    return _entities_module


# ============== REAL ChatMessageHandler Tests ==============


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestChatMessageHandlerReal:
    """Tests for real ChatMessageHandler class."""

    @pytest.mark.asyncio
    async def test_prevent_default_without_reply_interrupts(self, fake_app, mock_event_ctx):
        """prevent_default without reply chain yields INTERRUPT."""
        from tests.factories import text_query

        chat = get_chat_handler()
        entities = get_entities()

        mock_event_ctx.is_prevented_default.return_value = True
        mock_event_ctx.event.reply_message_chain = None
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)

        handler = chat.ChatMessageHandler(fake_app)
        query = text_query('hello')

        results = []
        async for result in handler.handle(query):
            results.append(result)

        assert len(results) == 1
        assert results[0].result_type == entities.ResultType.INTERRUPT

    @pytest.mark.asyncio
    async def test_prevent_default_with_reply_continues(self, fake_app, mock_event_ctx):
        """prevent_default with reply yields CONTINUE and updates resp_messages."""
        from tests.factories import text_query, text_chain

        chat = get_chat_handler()
        entities = get_entities()

        reply_chain = text_chain('plugin reply')
        mock_event_ctx.is_prevented_default.return_value = True
        mock_event_ctx.event.reply_message_chain = reply_chain
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)

        handler = chat.ChatMessageHandler(fake_app)
        query = text_query('hello')
        query.resp_messages = []

        results = []
        async for result in handler.handle(query):
            results.append(result)

        assert len(results) == 1
        assert results[0].result_type == entities.ResultType.CONTINUE
        assert len(query.resp_messages) == 1
        assert query.resp_messages[0] == reply_chain

    @pytest.mark.asyncio
    @pytest.mark.parametrize('alteration_kind', ['string', 'element', 'list'])
    async def test_user_message_alter_reaches_orchestrator(
        self, fake_app, mock_event_ctx, chat_session, alteration_kind
    ):
        """The runner receives the exact plugin alteration before it starts."""
        from langbot_plugin.api.entities.builtin.provider.message import ContentElement, Message

        from tests.factories import text_query

        handler_query = text_query('original')
        handler_query.user_message = Message(role='user', content='original')
        handler_query.session = chat_session
        expected = [ContentElement.from_text('altered text')]
        if alteration_kind == 'string':
            alteration = 'altered text'
        elif alteration_kind == 'element':
            alteration = expected[0]
        else:
            expected.append(ContentElement.from_image_url('https://example.com/input.png'))
            alteration = expected
        mock_event_ctx.event.user_message_alter = alteration
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)
        received = []

        async def run_from_query(query):
            received.append(query.user_message.model_copy(deep=True))
            yield Message(role='assistant', content='ok')

        fake_app.agent_run_orchestrator.run_from_query = run_from_query
        handler = get_chat_handler().ChatMessageHandler(fake_app)

        results = [result async for result in handler.handle(handler_query)]

        assert received == [Message(role='user', content=expected)]
        assert handler_query.user_message.content == expected
        assert len(results) == 1
        assert results[0].result_type == get_entities().ResultType.CONTINUE
        assert results[0].new_query is handler_query
        assert [message.content for message in handler_query.resp_messages] == ['ok']

    @pytest.mark.asyncio
    async def test_adapter_without_stream_method_defaults_non_stream(
        self, fake_app, mock_event_ctx, set_runner, chat_session
    ):
        """Adapter without is_stream_output_supported defaults to non-stream."""
        from tests.factories import text_query
        from langbot_plugin.api.entities.builtin.provider.message import Message, ContentElement

        chat = get_chat_handler()

        mock_event_ctx.is_prevented_default.return_value = False
        mock_event_ctx.event.user_message_alter = None
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)

        query = text_query('test')
        query.adapter = Mock(spec=[])
        query.user_message = Message(role='user', content=[ContentElement.from_text('test')])
        query.session = chat_session

        class SingleRunner:
            name = 'local-agent'

            def __init__(self, app, config):
                self.app = app
                self.config = config

            async def run(self, query):
                yield Message(role='assistant', content='response')

        set_runner(SingleRunner)

        handler = chat.ChatMessageHandler(fake_app)

        results = []
        async for result in handler.handle(query):
            results.append(result)

        assert len(results) == 1
        assert results[0].result_type == get_entities().ResultType.CONTINUE
        assert [(message.role, message.content) for message in query.resp_messages] == [('assistant', 'response')]

    @pytest.mark.asyncio
    @pytest.mark.parametrize('is_stream', [False, True])
    async def test_attachment_only_completion_with_empty_tool_calls(
        self, fake_app, mock_event_ctx, chat_session, is_stream
    ):
        """Log formatting must not interrupt an attachment-only response."""
        from langbot_plugin.api.entities.builtin.platform.message import File, MessageChain
        from langbot_plugin.api.entities.builtin.provider.message import Message

        from tests.factories import text_query

        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)
        query = text_query('send the report')
        query.session = chat_session
        query.adapter.is_stream_output_supported = AsyncMock(return_value=is_stream)
        query.adapter.create_message_card = AsyncMock()
        attachments = MessageChain([File(name='report.txt', base64='b2s=')])

        async def run_from_query(_query):
            yield Message(role='assistant', content=None, tool_calls=[], attachments=attachments)

        fake_app.agent_run_orchestrator.run_from_query = run_from_query
        handler = get_chat_handler().ChatMessageHandler(fake_app)
        results = [result async for result in handler.handle(query)]

        assert len(results) == 1
        assert results[0].result_type == get_entities().ResultType.CONTINUE, results[0].debug_notice
        assert query.resp_messages[-1].get_content_platform_message_chain() == attachments

    @pytest.mark.asyncio
    @pytest.mark.parametrize('is_stream', [False, True])
    async def test_closing_handler_closes_agent_run_in_same_task(
        self, fake_app, mock_event_ctx, chat_session, is_stream
    ):
        """Closing the handler at a yield closes the Agent run in this task (LANG-814).

        The pipeline closes the handler when a later stage (SendResponseBackStage)
        fails. The run must not be left to the asyncgen GC finalizer.
        """
        import asyncio

        from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk

        from tests.factories import text_query

        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)
        query = text_query('hello')
        query.session = chat_session
        query.adapter.is_stream_output_supported = AsyncMock(return_value=is_stream)
        query.adapter.create_message_card = AsyncMock()
        closed = []

        async def run_from_query(_query):
            try:
                if is_stream:
                    yield MessageChunk(role='assistant', content='first', is_final=True)
                    yield MessageChunk(role='assistant', content='second', is_final=True)
                else:
                    yield Message(role='assistant', content='first')
                    yield Message(role='assistant', content='second')
            finally:
                await asyncio.sleep(0)
                closed.append(asyncio.current_task())

        fake_app.agent_run_orchestrator.run_from_query = run_from_query
        handler = get_chat_handler().ChatMessageHandler(fake_app).handle(query)

        first = await anext(handler)
        assert first.result_type == get_entities().ResultType.CONTINUE
        await handler.aclose()

        assert closed == [asyncio.current_task()]


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestChatHandlerStreaming:
    """Tests for streaming behavior."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('with_tool_call', [False, True])
    async def test_terminal_delta_and_snapshot_close_card_once(
        self, fake_app, mock_event_ctx, set_runner, with_tool_call
    ):
        from tests.factories import text_query
        from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk
        from langbot_plugin.api.entities.builtin.platform.message import File, MessageChain

        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)
        query = text_query('stream test')
        query.adapter = Mock()
        query.adapter.is_stream_output_supported = AsyncMock(return_value=True)
        query.adapter.create_message_card = AsyncMock()
        attachments = MessageChain([File(url='https://example.com/file.txt', name='file.txt')])

        class StreamRunner:
            def __init__(self, app, config):
                pass

            async def run(self, query):
                if with_tool_call:
                    yield MessageChunk(
                        role='assistant',
                        is_final=True,
                        tool_calls=[
                            {'id': 'call-1', 'type': 'function', 'function': {'name': 'search', 'arguments': '{}'}}
                        ],
                    )
                yield MessageChunk(role='assistant', content='hello')
                yield MessageChunk(role='assistant', content='hello world', is_final=True)
                completed = Message(role='assistant', content='hello world')
                completed.attachments = attachments
                yield completed

        set_runner(StreamRunner)
        handler = get_chat_handler().ChatMessageHandler(fake_app)
        handler._ensure_conversation_for_history = AsyncMock()
        delivered = []
        async for stage_result in handler.handle(query):
            assert stage_result.result_type == get_entities().ResultType.CONTINUE
            delivered.append(query.resp_messages[-1])
        assert [result.content for result in delivered if result.content] == ['hello', 'hello world']
        if with_tool_call:
            assert delivered[0].tool_calls
            assert not delivered[0].is_final
        assert sum(result.is_final for result in delivered) == 1
        assert delivered[-1].attachments is attachments
        assert len({result.resp_message_id for result in delivered}) == 1
        query.adapter.create_message_card.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_streaming_chunks_collected(self, fake_app, mock_event_ctx, set_runner, chat_session):
        """Streaming produces multiple results."""
        from tests.factories import text_query
        from langbot_plugin.api.entities.builtin.provider.message import Message, ContentElement, MessageChunk

        chat = get_chat_handler()

        mock_event_ctx.is_prevented_default.return_value = False
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)

        query = text_query('stream test')
        query.adapter = Mock()
        query.adapter.is_stream_output_supported = AsyncMock(return_value=True)
        query.adapter.create_message_card = AsyncMock()
        query.user_message = Message(role='user', content=[ContentElement.from_text('test')])
        query.session = chat_session

        first_chunk = '0123456789abcdefghij plus more'
        final_chunk = first_chunk + ' and a final word'

        class StreamRunner:
            name = 'local-agent'

            def __init__(self, app, config):
                self.app = app
                self.config = config

            async def run(self, query):
                yield MessageChunk(role='assistant', content=first_chunk, is_final=False)
                yield MessageChunk(role='assistant', content=final_chunk, is_final=True)

        set_runner(StreamRunner)

        handler = chat.ChatMessageHandler(fake_app)

        results = []
        delivered = []
        async for result in handler.handle(query):
            results.append(result)
            delivered.append(query.resp_messages[-1])

        assert len(results) == 2
        assert all(result.result_type == get_entities().ResultType.CONTINUE for result in results)
        assert [chunk.content for chunk in delivered] == [first_chunk, final_chunk]
        fake_app.logger.info.assert_any_call(
            f'Conversation({query.query_id}) Streaming started: assistant: 012345678...'
        )
        assert [chunk.is_final for chunk in delivered] == [False, True]
        assert len({chunk.resp_message_id for chunk in delivered}) == 1
        query.adapter.create_message_card.assert_awaited_once()


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestChatHandlerExceptions:
    """Tests for exception handling."""

    @pytest.mark.asyncio
    async def test_runner_exception_yields_interrupt(self, fake_app, mock_event_ctx, set_runner):
        """Runner exception yields INTERRUPT with error notices."""
        from tests.factories import text_query
        from langbot_plugin.api.entities.builtin.provider.message import Message

        chat = get_chat_handler()
        entities = get_entities()

        mock_event_ctx.is_prevented_default.return_value = False
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)

        query = text_query('fail test')
        query.adapter = Mock()
        query.adapter.is_stream_output_supported = AsyncMock(return_value=False)
        query.user_message = Message(role='user', content=[])

        query.pipeline_config = {
            'output': {'misc': {'exception-handling': 'show-hint', 'failure-hint': 'Request failed.'}},
            'ai': {
                'runner': {'id': 'plugin:langbot-team/LocalAgent/default'},
                'runner_config': {
                    'plugin:langbot-team/LocalAgent/default': {
                        'prompt': 'default',
                        'model': {'primary': 'test'},
                    },
                },
            },
        }

        class FailingRunner:
            name = 'local-agent'

            def __init__(self, app, config):
                self.app = app
                self.config = config

            async def run(self, query):
                raise ValueError('API error')
                yield

        set_runner(FailingRunner)

        handler = chat.ChatMessageHandler(fake_app)

        results = []
        async for result in handler.handle(query):
            results.append(result)

        assert len(results) == 1
        assert results[0].result_type == entities.ResultType.INTERRUPT
        assert results[0].user_notice == 'Request failed.'
        assert results[0].error_notice is not None

    @pytest.mark.asyncio
    async def test_exception_show_error_mode(self, fake_app, mock_event_ctx, set_runner):
        """show-error mode shows actual exception."""
        from tests.factories import text_query
        from langbot_plugin.api.entities.builtin.provider.message import Message

        chat = get_chat_handler()

        mock_event_ctx.is_prevented_default.return_value = False
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)

        query = text_query('error test')
        query.adapter = Mock()
        query.adapter.is_stream_output_supported = AsyncMock(return_value=False)
        query.user_message = Message(role='user', content=[])

        query.pipeline_config = {
            'output': {'misc': {'exception-handling': 'show-error'}},
            'ai': {
                'runner': {'id': 'plugin:langbot-team/LocalAgent/default'},
                'runner_config': {
                    'plugin:langbot-team/LocalAgent/default': {
                        'prompt': 'default',
                        'model': {'primary': 'test'},
                    },
                },
            },
        }

        class ErrorRunner:
            name = 'local-agent'

            def __init__(self, app, config):
                self.app = app
                self.config = config

            async def run(self, query):
                raise ValueError('Custom error')
                yield

        set_runner(ErrorRunner)

        handler = chat.ChatMessageHandler(fake_app)

        results = []
        async for result in handler.handle(query):
            results.append(result)

        assert results[0].user_notice == 'Custom error'

    @pytest.mark.asyncio
    async def test_exception_hide_mode(self, fake_app, mock_event_ctx, set_runner):
        """hide mode shows no user notice."""
        from tests.factories import text_query
        from langbot_plugin.api.entities.builtin.provider.message import Message

        chat = get_chat_handler()

        mock_event_ctx.is_prevented_default.return_value = False
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)

        query = text_query('hide test')
        query.adapter = Mock()
        query.adapter.is_stream_output_supported = AsyncMock(return_value=False)
        query.user_message = Message(role='user', content=[])

        query.pipeline_config = {
            'output': {'misc': {'exception-handling': 'hide'}},
            'ai': {
                'runner': {'id': 'plugin:langbot-team/LocalAgent/default'},
                'runner_config': {
                    'plugin:langbot-team/LocalAgent/default': {
                        'prompt': 'default',
                        'model': {'primary': 'test'},
                    },
                },
            },
        }

        class HideErrorRunner:
            name = 'local-agent'

            def __init__(self, app, config):
                self.app = app
                self.config = config

            async def run(self, query):
                raise RuntimeError('hidden')
                yield

        set_runner(HideErrorRunner)

        handler = chat.ChatMessageHandler(fake_app)

        results = []
        async for result in handler.handle(query):
            results.append(result)

        assert results[0].user_notice is None


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestChatHandlerHelper:
    """Tests for helper methods."""

    def test_response_size_limit_uses_instance_config(self, fake_app):
        from langbot_plugin.api.entities.builtin.provider.message import Message

        fake_app.instance_config.data['system'] = {'response_limits': {'max_generated_chars': 4}}
        chat = get_chat_handler()
        handler = chat.ChatMessageHandler(fake_app)

        with pytest.raises(RuntimeError, match='configured limit'):
            handler._check_response_size(Message(role='assistant', content='12345'))
