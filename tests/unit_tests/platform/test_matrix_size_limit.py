"""A Matrix homeserver refuses an event over 65,536 bytes, so long replies need several events."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import nio
import pytest

from langbot.pkg.platform.sources.matrix import MatrixAdapter
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
import langbot_plugin.api.entities.builtin.platform.message as pm


async def _reply(text: str) -> list[dict]:
    adapter = MatrixAdapter(
        {'homeserver_url': 'https://example.org', 'access_token': 'token', 'user_id': '@helper:example.org'},
        AsyncMock(spec=AbstractEventLogger),
    )
    adapter.client = SimpleNamespace(room_send=AsyncMock())
    source = SimpleNamespace(
        source_platform_object={
            'room': nio.MatrixRoom('!room:example.org', '@helper:example.org'),
            'event': SimpleNamespace(event_id='$question'),
        }
    )
    await adapter.reply_message(source, pm.MessageChain([pm.Plain(text=text)]), quote_origin=True)
    return [call.kwargs['content'] for call in adapter.client.room_send.await_args_list]


@pytest.mark.parametrize('piece', ['中', 'a', '"', '\x01', '😀', 'line of text\n'])
async def test_long_reply_is_sent_in_events_below_the_size_limit(piece):
    text = piece * (200_000 // len(piece.encode()))
    contents = await _reply(text)
    assert len(contents) > 1
    assert ''.join(content['body'] for content in contents) == text
    for content in contents:
        assert len(json.dumps(content, ensure_ascii=False, separators=(',', ':')).encode()) <= 60 * 1024
        assert content['msgtype'] == 'm.text'
        assert content['m.relates_to'] == {'m.in_reply_to': {'event_id': '$question'}}
    if piece.endswith('\n'):
        assert all(content['body'].endswith('\n') for content in contents)


@pytest.mark.parametrize('text', ['', 'hello', '中' * 18_000], ids=['empty', 'short', 'below-the-limit'])
async def test_reply_that_fits_stays_whole(text):
    assert [content['body'] for content in await _reply(text)] == [text]
