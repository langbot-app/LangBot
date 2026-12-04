"""
Unit tests for CommandHandler - REAL imports.

Tests the actual CommandHandler class from production code.
Uses tests.utils.import_isolation to break circular import chain safely.
"""

from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, Mock

from tests.factories import FakeApp, command_query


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
    clear = get_handler_modules_to_clear('command')

    with isolated_sys_modules(mocks=mocks, clear=clear):
        yield


@pytest.fixture
def fake_app():
    """Create FakeApp instance."""
    return FakeApp()


@pytest.fixture
def mock_event_ctx():
    """Create mock event context."""
    ctx = Mock()
    ctx.is_prevented_default = Mock(return_value=False)
    ctx.event = Mock()
    ctx.event.reply_message_chain = None
    return ctx


@pytest.fixture
def mock_execute_factory():
    """Factory fixture to create mock cmd_mgr.execute generators."""

    def _create_execute(
        text: str | None = 'ok',
        error: str | None = None,
        image_url: str | None = None,
        image_base64: str | None = None,
        file_url: str | None = None,
    ):
        async def mock_execute(command_text, full_command_text, query, session):
            ret = Mock()
            ret.text = text
            ret.error = error
            ret.image_url = image_url
            ret.image_base64 = image_base64
            ret.file_url = file_url
            yield ret

        return mock_execute

    return _create_execute


# ============== CACHED LAZY IMPORTS ==============

_command_handler_module = None
_entities_module = None


def get_command_handler():
    """Import CommandHandler after circular import chain is mocked."""
    global _command_handler_module
    if _command_handler_module is None:
        from importlib import import_module

        _command_handler_module = import_module('langbot.pkg.pipeline.process.handlers.command')
    return _command_handler_module


def get_entities():
    """Import pipeline entities - uses real module."""
    global _entities_module
    if _entities_module is None:
        from importlib import import_module

        _entities_module = import_module('langbot.pkg.pipeline.entities')
    return _entities_module


# ============== REAL CommandHandler Tests ==============


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestCommandHandlerReal:
    """Tests for real CommandHandler class."""

    @pytest.mark.asyncio
    async def test_command_parsing_extracts_command_name(self, fake_app, mock_event_ctx):
        """Command text is extracted after prefix."""
        command = get_command_handler()
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)

        executed_commands = []

        async def track_execute(command_text, full_command_text, query, session):
            executed_commands.append(command_text)
            ret = Mock()
            ret.text = 'ok'
            ret.error = None
            ret.image_url = None
            ret.image_base64 = None
            ret.file_url = None
            yield ret

        fake_app.cmd_mgr.execute = track_execute

        handler = command.CommandHandler(fake_app)
        query = command_query('help arg1 arg2')

        results = []
        async for result in handler.handle(query):
            results.append(result)

        assert executed_commands[0] == 'help arg1 arg2'

    @pytest.mark.asyncio
    async def test_command_does_not_emit_events(self, fake_app, mock_execute_factory):
        """CommandHandler executes directly without emitting PersonCommandSent or GroupCommandSent."""
        command = get_command_handler()
        fake_app.plugin_connector.emit_event = AsyncMock()
        fake_app.cmd_mgr.execute = mock_execute_factory()

        handler = command.CommandHandler(fake_app)
        query = command_query('help')

        results = []
        async for result in handler.handle(query):
            results.append(result)

        fake_app.plugin_connector.emit_event.assert_not_called()

    @pytest.mark.asyncio
    async def test_command_custom_prefix_matching(self, fake_app, mock_execute_factory):
        """CommandHandler respects custom prefix configured on bot."""
        command = get_command_handler()
        fake_app.plugin_connector.emit_event = AsyncMock()

        executed = []

        async def track_execute(command_text, full_command_text, query, session):
            executed.append(command_text)
            ret = Mock()
            ret.text = 'ok'
            ret.error = None
            ret.image_url = None
            ret.image_base64 = None
            ret.file_url = None
            yield ret

        fake_app.cmd_mgr.execute = track_execute
        fake_app.bot_service = Mock()
        fake_app.bot_service.get_bot = AsyncMock(
            return_value={'command_settings': {'enabled': True, 'prefixes': ['!', '//']}}
        )

        handler = command.CommandHandler(fake_app)
        query = command_query('test')
        query.bot_uuid = 'bot-custom'
        # The raw text has '//' prefix
        from tests.factories.message import text_chain

        query.message_chain = text_chain('//run action')

        results = []
        async for result in handler.handle(query):
            results.append(result)

        assert executed[0] == 'run action'

    @pytest.mark.asyncio
    async def test_command_reads_from_platform_mgr_without_db(self, fake_app, mock_execute_factory):
        """CommandHandler reads prefixes from in-memory RuntimeBot in platform_mgr without hitting bot_service."""
        command = get_command_handler()
        fake_app.cmd_mgr.execute = Mock(wraps=mock_execute_factory(text='ok'))
        mock_runtime_bot = Mock()
        mock_runtime_bot.bot_entity = Mock(command_settings={'enabled': True, 'prefixes': ['#']})
        fake_app.platform_mgr = Mock(get_bot_by_uuid=AsyncMock(return_value=mock_runtime_bot))
        fake_app.bot_service = Mock(get_bot=AsyncMock())

        handler = command.CommandHandler(fake_app)
        query = command_query('run task', prefix='#', bot_uuid='bot-runtime')
        (result,) = [result async for result in handler.handle(query)]

        fake_app.platform_mgr.get_bot_by_uuid.assert_awaited_once_with(query._execution_context, 'bot-runtime')
        fake_app.bot_service.get_bot.assert_not_called()
        fake_app.cmd_mgr.execute.assert_called_once_with(
            command_text='run task',
            full_command_text='#run task',
            query=query,
            session=fake_app.sess_mgr.get_session.return_value,
        )
        assert result.new_query is query
        assert result.result_type == get_entities().ResultType.CONTINUE
        assert query.resp_messages[0].content[0].text == 'ok'

    @pytest.mark.asyncio
    async def test_group_mention_command_strips_at_for_dispatch(self, fake_app):
        """A leading @mention must not hide the command from dispatch."""
        from langbot_plugin.api.entities.builtin.platform.message import At, MessageChain, Plain

        command = get_command_handler()
        seen = []

        async def track_execute(command_text, full_command_text, query, session):
            seen.append((command_text, full_command_text))
            ret = Mock()
            ret.text = 'ok'
            ret.error = None
            ret.image_url = None
            ret.image_base64 = None
            ret.file_url = None
            yield ret

        fake_app.cmd_mgr.execute = track_execute
        runtime_bot = Mock()
        runtime_bot.bot_entity = Mock(command_settings={'enabled': True, 'prefixes': ['!']})
        fake_app.platform_mgr = Mock(get_bot_by_uuid=AsyncMock(return_value=runtime_bot))
        query = command_query('!new')
        query.bot_uuid = 'bot-1'
        query.message_chain = MessageChain([At(target='bot-1'), Plain(text='!new')])

        results = [result async for result in command.CommandHandler(fake_app).handle(query)]

        assert seen == [('new', '!new')]
        assert results

    @pytest.mark.asyncio
    async def test_command_result_text(self, fake_app, mock_event_ctx, mock_execute_factory):
        """Text result is added to resp_messages."""
        command = get_command_handler()
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)
        fake_app.cmd_mgr.execute = mock_execute_factory(text='Command output')

        handler = command.CommandHandler(fake_app)
        query = command_query('echo')
        query.resp_messages = []

        results = []
        async for result in handler.handle(query):
            results.append(result)

        assert len(query.resp_messages) == 1
        msg = query.resp_messages[0]
        assert msg.role == 'command'
        assert len(msg.content) == 1
        assert msg.content[0].type == 'text'
        assert msg.content[0].text == 'Command output'

    @pytest.mark.asyncio
    async def test_command_result_error(self, fake_app, mock_event_ctx, mock_execute_factory):
        """Error result creates error message."""
        command = get_command_handler()
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)
        error = '0123456789abcdefghij more details\nsecond line'
        fake_app.cmd_mgr.execute = mock_execute_factory(text=None, error=error)

        handler = command.CommandHandler(fake_app)
        query = command_query('fail')
        query.resp_messages = []

        results = []
        async for result in handler.handle(query):
            results.append(result)

        assert len(query.resp_messages) == 1
        msg = query.resp_messages[0]
        assert msg.role == 'command'
        assert msg.content == error
        fake_app.logger.info.assert_any_call(f'Command({query.query_id}) error: 0123456789abcdefghij...')

    @pytest.mark.asyncio
    async def test_command_result_image_url(self, fake_app, mock_event_ctx, mock_execute_factory):
        """Image URL result is added to content."""
        command = get_command_handler()
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)
        fake_app.cmd_mgr.execute = mock_execute_factory(
            text='Here is the image:', image_url='https://example.com/image.png'
        )

        handler = command.CommandHandler(fake_app)
        query = command_query('image')
        query.resp_messages = []

        results = []
        async for result in handler.handle(query):
            results.append(result)

        msg = query.resp_messages[0]
        assert len(msg.content) == 2
        assert msg.content[0].type == 'text'
        assert msg.content[1].type == 'image_url'
        assert msg.content[0].text == 'Here is the image:'
        assert msg.content[1].image_url.url == 'https://example.com/image.png'

    @pytest.mark.asyncio
    async def test_command_result_empty_interrupts(self, fake_app, mock_event_ctx, mock_execute_factory):
        """Empty result yields INTERRUPT."""
        command = get_command_handler()
        entities = get_entities()
        fake_app.plugin_connector.emit_event = AsyncMock(return_value=mock_event_ctx)
        fake_app.cmd_mgr.execute = mock_execute_factory(text=None)

        handler = command.CommandHandler(fake_app)
        query = command_query('empty')

        results = []
        async for result in handler.handle(query):
            results.append(result)

        assert results[0].result_type == entities.ResultType.INTERRUPT
