from __future__ import annotations

from unittest.mock import Mock

import langbot_plugin.api.entities.builtin.provider.message as provider_message
import pytest

# Initialize the application import graph before importing a leaf handler. This
# matches normal startup and avoids handler -> app -> handler partial imports.
from langbot.pkg.core import app  # noqa: F401

from langbot.pkg.pipeline.process.handler import MessageHandler  # noqa: E402


class _StubHandler(MessageHandler):
    async def handle(self, query):
        raise NotImplementedError


handler = _StubHandler(ap=Mock())


@pytest.mark.parametrize(
    'source,summary',
    [
        ('short text', 'short text'),
        ('0123456789abcdefghij', '0123456789abcdefghij'),
        ('0123456789abcdefghijk', '0123456789abcdefghij...'),
        ('first line\nsecond line', 'first line...'),
    ],
)
def test_shared_log_preview_keeps_only_the_bounded_first_line(source, summary):
    assert handler.cut_str(source) == summary


def test_chat_handler_formats_tool_call_request_log():
    result = provider_message.Message(
        role='assistant',
        content='',
        tool_calls=[
            provider_message.ToolCall(
                id='call-1',
                type='function',
                function=provider_message.FunctionCall(name='exec', arguments='{}'),
            )
        ],
    )

    summary = handler.format_result_log(result)

    assert summary == 'assistant: requested tools: exec'


def test_chat_handler_formats_tool_result_log():
    result = provider_message.Message(
        role='tool',
        content='{"status":"completed","exit_code":0,"backend":"podman","stdout":"42\\n"}',
        tool_call_id='call-1',
    )

    summary = handler.format_result_log(result)

    # Tool results use generic cut_str truncation
    assert summary is not None
    assert summary.startswith('tool: {"status":"com')
    assert summary.endswith('...')


def test_chat_handler_formats_tool_error_log():
    result = provider_message.MessageChunk(
        role='tool',
        content='err: host_path must point to an existing directory on the host',
        tool_call_id='call-1',
        is_final=True,
    )

    summary = handler.format_result_log(result)

    assert summary is not None
    assert summary.startswith('tool error: err: host_path must')
    assert summary.endswith('...')


def test_chat_handler_skips_empty_assistant_log():
    result = provider_message.Message(role='assistant', content='')

    summary = handler.format_result_log(result)

    assert summary is None


@pytest.mark.parametrize('kind', [provider_message.Message, provider_message.MessageChunk])
def test_empty_tool_list_preserves_text_preview(kind):
    result = kind(role='assistant', content='answer', tool_calls=[])
    assert handler.format_result_log(result) == 'assistant: answer', 'empty tools changed the reply preview'
