from unittest.mock import AsyncMock

import pytest

from tests.unit_tests.platform.test_slack_eba_adapter import make_adapter, slack_event
from langbot_plugin.api.entities.builtin.platform import events, message


@pytest.mark.asyncio
async def test_slack_connect_file_stub_preserves_message_for_the_pipeline_and_eba(monkeypatch):
    adapter = make_adapter()
    event = slack_event('channel', text='Please review these notes')
    event['event']['files'] = [
        {'id': 'F-STUB', 'mode': 'file_access', 'file_access': 'check_file_info'},
        {'id': 'F-OK', 'name': 'ok.txt', 'url_private_download': 'https://files.slack.com/ok'},
    ]
    download = AsyncMock(return_value=(b'notes', 'text/plain'))
    monkeypatch.setattr('langbot.pkg.platform.adapters.slack.message_converter.download_media', download)
    pipeline = AsyncMock()
    eba = AsyncMock()
    adapter.register_listener(events.GroupMessage, pipeline)
    adapter.register_listener(events.MessageReceivedEvent, eba)
    await adapter._handle_native_event(event)
    for listener in (pipeline, eba):
        listener.assert_awaited_once()
        chain = listener.await_args.args[0].message_chain
        assert [part.text for part in chain if isinstance(part, message.Plain)] == [
            '[Slack Connect attachment unavailable]',
            'Please review these notes',
        ]
        assert [part.name for part in chain if isinstance(part, message.File)] == ['ok.txt']
    assert [call.args[0] for call in download.await_args_list] == ['https://files.slack.com/ok'] * 2
