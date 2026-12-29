from __future__ import annotations

import itertools
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

import langbot.pkg.platform.adapters.discord.adapter as discord_adapter_module
from langbot.pkg.platform.adapters.discord.adapter import DiscordAdapter
from langbot.pkg.platform.adapters.discord.message_split import DISCORD_MESSAGE_LIMIT, split_discord_text
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message


class DummyLogger(AbstractEventLogger):
    async def info(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def debug(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def warning(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def error(self, text, images=None, message_session_id=None, no_throw=True):
        pass


def make_adapter() -> DiscordAdapter:
    return DiscordAdapter({'client_id': '123', 'token': 'fake'}, DummyLogger())


class StrictDiscordChannel:
    """Fake channel that rejects oversized content the way the Discord API does."""

    _ids = itertools.count(1000)

    def __init__(self, channel_id: int = 789):
        self.id = channel_id
        self.sent: list[dict] = []

    async def send(self, content=None, **kwargs):
        if content is not None and len(content) > DISCORD_MESSAGE_LIMIT:
            raise discord.HTTPException(
                SimpleNamespace(status=400, reason='Bad Request'),
                {
                    'code': 50035,
                    'message': 'Invalid Form Body',
                    'errors': {'content': 'Must be 2000 or fewer in length.'},
                },
            )
        self.sent.append({'content': content, **kwargs})
        message = SimpleNamespace(id=next(self._ids), content=content, edit=AsyncMock())
        message.edit.side_effect = self._edit
        return message

    async def _edit(self, content=None, **kwargs):
        if content is not None and len(content) > DISCORD_MESSAGE_LIMIT:
            raise discord.HTTPException(SimpleNamespace(status=400, reason='Bad Request'), 'too long')
        return SimpleNamespace(id=0, content=content)


def long_reply(length: int = 5000) -> str:
    lines = [f'Line {i}: ' + 'lorem ipsum dolor sit amet ' * 3 for i in range(400)]
    text = '\n'.join(lines)
    assert len(text) >= length
    return text[:length]


def test_split_returns_short_text_unchanged():
    assert split_discord_text('hello') == ['hello']
    assert split_discord_text('x' * 2000) == ['x' * 2000]
    assert split_discord_text('') == []
    assert split_discord_text('  \n ') == []


def test_split_prefers_newlines_then_whitespace_and_keeps_text():
    text = long_reply(5000)
    chunks = split_discord_text(text)
    assert len(chunks) == 3
    assert all(len(chunk) <= 2000 for chunk in chunks)
    # Cuts happen at line breaks, which are consumed by the message boundary.
    assert '\n'.join(chunks) == text
    assert all(chunk.startswith('Line ') for chunk in chunks)

    words = ' '.join(['word'] * 1000)
    chunks = split_discord_text(words)
    assert all(len(chunk) <= 2000 for chunk in chunks)
    assert ' '.join(chunks) == words
    assert all(not chunk.startswith(' ') and not chunk.endswith(' ') for chunk in chunks)


def test_split_hard_cut_keeps_emoji_sequences_and_combining_marks():
    family = '\U0001f468‍\U0001f469‍\U0001f467'  # ZWJ sequence
    text = 'a' * 1998 + family + 'b' * 10
    chunks = split_discord_text(text)
    assert ''.join(chunks) == text
    assert all(len(chunk) <= 2000 for chunk in chunks)
    assert chunks[0] == 'a' * 1998

    text = 'a' * 1999 + 'é' + 'b'
    chunks = split_discord_text(text)
    assert ''.join(chunks) == text
    assert chunks[1].startswith('é')

    text = '\U0001f600' * 4500  # non-BMP characters never get split
    chunks = split_discord_text(text)
    assert ''.join(chunks) == text
    assert all(len(chunk) <= 2000 for chunk in chunks)


def test_hard_cut_keeps_zero_combining_class_marks_with_their_base():
    head = 'a' * 1999
    for cluster in ('\u0915\u093f', '\u0e01\u0e31', 'x\u20dd'):
        tail = cluster + '!'
        assert split_discord_text(head + tail) == [head, tail]


def test_split_keeps_flag_when_hard_cut_would_split_it():
    flag = '\U0001f1e8\U0001f1f3'
    head = 'a' * 1999
    tail = flag + ' is available'
    assert split_discord_text(head + tail) == [head, tail]


def test_split_keeps_pairing_in_a_run_of_regional_indicators():
    first = '\U0001f1e8\U0001f1f3'
    second = '\U0001f1ef\U0001f1f5'
    for head_length in (1997, 1998):
        head = 'a' * head_length + first
        tail = second + '!'
        assert split_discord_text(head + tail) == [head, tail]


def test_split_closes_and_reopens_code_fences():
    code = '\n'.join(f'print({i})  # some code' for i in range(300))
    text = 'Here is the code:\n```python\n' + code + '\n```\nDone.'
    chunks = split_discord_text(text)
    assert len(chunks) > 1
    assert all(len(chunk) <= 2000 for chunk in chunks)
    for chunk in chunks:
        # Every chunk renders on its own: fences are balanced.
        fences = [line for line in chunk.split('\n') if line.strip().startswith('```')]
        assert len(fences) % 2 == 0, chunk
    for chunk in chunks[1:]:
        assert chunk.startswith('```python\n')
    for chunk in chunks[:-1]:
        assert chunk.endswith('\n```')
    assert chunks[-1].endswith('```\nDone.')
    body_lines = [line for chunk in chunks for line in chunk.split('\n') if line.startswith('print(')]
    assert body_lines == code.split('\n')


def test_split_one_line_code_block_does_not_open_a_fence():
    text = '```pip install langbot```\n' + long_reply(4000)
    chunks = split_discord_text(text)
    # Plain text stays plain: no fence is closed or reopened around it.
    assert '\n'.join(chunks) == text

    code = '\n'.join(f'print({i})' for i in range(400))
    text = '```pip install langbot```\n```python\n' + code + '\n```'
    chunks = split_discord_text(text)
    assert len(chunks) > 1
    assert chunks[0].startswith('```pip install langbot```\n```python\n')
    for chunk in chunks[1:]:
        assert chunk.startswith('```python\nprint(')
    for chunk in chunks[:-1]:
        assert chunk.endswith('\n```')
    body_lines = [line for chunk in chunks for line in chunk.split('\n') if line.startswith('print(')]
    assert body_lines == code.split('\n')


def test_split_outside_code_fence_does_not_add_fences():
    text = '```\nshort\n```\n' + long_reply(4000)
    chunks = split_discord_text(text)
    assert chunks[0].startswith('```\nshort\n```')
    assert not chunks[1].startswith('```')


@pytest.mark.asyncio
async def test_reply_message_splits_long_reply_and_quotes_only_first(monkeypatch):
    monkeypatch.setattr(discord_adapter_module.discord, 'Message', SimpleNamespace)
    adapter = make_adapter()
    channel = StrictDiscordChannel()
    source_message = SimpleNamespace(channel=channel)
    source = platform_events.MessageReceivedEvent(message_id=1, source_platform_object=source_message)
    text = long_reply(5000)

    result = await adapter.reply_message(
        source,
        platform_message.MessageChain(
            [
                platform_message.Plain(text=text),
                platform_message.File(name='result.txt', base64='T0s='),
            ]
        ),
        quote_origin=True,
    )

    assert len(channel.sent) == 3
    assert '\n'.join(sent['content'] for sent in channel.sent) == text
    assert channel.sent[0]['reference'] is source_message
    assert all('reference' not in sent and 'mention_author' not in sent for sent in channel.sent[1:])
    assert 'files' not in channel.sent[0] and 'files' not in channel.sent[1]
    assert channel.sent[2]['files'][0].filename == 'result.txt'
    assert result.message_id == result.raw['message_ids'][0]
    assert len(result.raw['message_ids']) == 3


@pytest.mark.asyncio
async def test_proactive_send_message_splits_long_text():
    adapter = make_adapter()
    channel = StrictDiscordChannel()
    object.__setattr__(adapter, '_get_channel', AsyncMock(return_value=channel))
    text = long_reply(5000)

    result = await adapter.send_message(
        'person', '789', platform_message.MessageChain([platform_message.Plain(text=text)])
    )

    assert len(channel.sent) == 3
    assert '\n'.join(sent['content'] for sent in channel.sent) == text
    assert result.message_id is not None


@pytest.mark.asyncio
async def test_strict_channel_rejects_unsplit_text():
    channel = StrictDiscordChannel()
    with pytest.raises(discord.HTTPException, match='2000 or fewer'):
        await channel.send(content='x' * 2001)


@pytest.mark.asyncio
async def test_recovered_reply_to_event_splits_and_quotes_first(monkeypatch):
    adapter = make_adapter()
    channel = StrictDiscordChannel()
    adapter._get_channel = AsyncMock(return_value=channel)
    monkeypatch.setattr(adapter.bot, 'get_guild', Mock(return_value=None))
    text = long_reply(4500)

    await adapter.reply_to_event(
        context={
            'quote_origin': True,
            'delivery': {'reply_target': {'message_id': '88', 'chat_id': '789'}},
        },
        target_type='person',
        target_id='789',
        message=platform_message.MessageChain([platform_message.Plain(text=text)]),
    )

    assert len(channel.sent) == 3
    assert channel.sent[0]['reference'].message_id == 88
    assert all('reference' not in sent for sent in channel.sent[1:])


@pytest.mark.asyncio
async def test_interaction_followup_splits_long_reply(monkeypatch):
    monkeypatch.setattr(discord_adapter_module.discord, 'Interaction', SimpleNamespace)
    adapter = make_adapter()
    channel = StrictDiscordChannel()
    followup = SimpleNamespace(send=AsyncMock(side_effect=channel.send))
    source = platform_events.MessageReceivedEvent(
        message_id=1, source_platform_object=SimpleNamespace(followup=followup)
    )
    text = long_reply(5000)

    await adapter.reply_message(source, platform_message.MessageChain([platform_message.Plain(text=text)]))

    assert len(channel.sent) == 3
    assert all(sent['wait'] is True for sent in channel.sent)


@pytest.mark.asyncio
async def test_edit_message_keeps_first_chunk_and_sends_overflow():
    adapter = make_adapter()
    channel = StrictDiscordChannel()
    original = SimpleNamespace(edit=AsyncMock())
    channel.fetch_message = AsyncMock(return_value=original)
    object.__setattr__(adapter, '_get_channel', AsyncMock(return_value=channel))
    text = long_reply(5000)

    await adapter.edit_message('person', '789', '1', platform_message.MessageChain([platform_message.Plain(text=text)]))

    edited = original.edit.await_args.kwargs['content']
    assert len(edited) <= 2000
    assert '\n'.join([edited] + [sent['content'] for sent in channel.sent]) == text


@pytest.mark.asyncio
async def test_stream_final_splits_on_line_boundaries():
    adapter = make_adapter()
    channel = StrictDiscordChannel()
    adapter._stream_buffer['stream'] = {
        'channel': channel,
        'sent_message': None,
        'last_content': '',
        'chunk_count': 0,
        'updated_at': 0,
    }
    source = platform_events.MessageReceivedEvent(message_id=1)
    text = long_reply(5000)
    await adapter.reply_message_chunk(
        source,
        {'resp_message_id': 'stream'},
        platform_message.MessageChain([platform_message.Plain(text=text)]),
        is_final=True,
    )
    assert '\n'.join(sent['content'] for sent in channel.sent) == text
    assert len(channel.sent) == 3
