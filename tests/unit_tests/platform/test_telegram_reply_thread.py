"""Ordinary supergroup replies are not forum topics.

Telegram sets ``message_thread_id`` on a reply in a normal supergroup to the
root message of that reply thread. ``is_topic_message`` is true only for a
topic in a forum supergroup or in a private chat with topic mode enabled.
"""

from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import telegram

from langbot.pkg.message_policy import schema
from langbot.pkg.message_policy.runtime import MessagePolicyRuntime
from langbot.pkg.platform.adapters.telegram.adapter import TelegramAdapter
from langbot.pkg.platform.sources.telegram import TelegramAdapter as LegacyTelegramAdapter
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message

GROUP_ID = -1001234567890
THREAD_ID = 12345
SENDER_ID = 4242
BOT_USERNAME = 'example_bot'


class _Logger(AbstractEventLogger):
    async def info(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def debug(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def warning(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def error(self, text, images=None, message_session_id=None, no_throw=True):
        pass


def _adapter() -> TelegramAdapter:
    return TelegramAdapter(
        {'token': '123456:ABCDEF_fake_token_for_object_parsing', 'markdown_card': False},
        _Logger(),
    )


def _message(**overrides) -> dict:
    payload = {
        'message_id': 20,
        'date': int(datetime.datetime.now(datetime.UTC).timestamp()),
        'chat': {
            'id': GROUP_ID,
            'type': 'supergroup',
            'title': 'Example group',
            'is_forum': False,
        },
        'from': {'id': SENDER_ID, 'is_bot': False, 'first_name': 'Sender'},
        'text': 'reply',
        'message_thread_id': THREAD_ID,
        'reply_to_message': {
            'message_id': THREAD_ID,
            'date': int(datetime.datetime.now(datetime.UTC).timestamp()),
            'chat': {'id': GROUP_ID, 'type': 'supergroup', 'title': 'Example group'},
            'from': {'id': 7, 'is_bot': False, 'first_name': 'Other'},
            'text': 'root',
        },
    }
    payload.update(overrides)
    return payload


def _update(adapter: TelegramAdapter, **overrides) -> telegram.Update:
    return telegram.Update.de_json({'update_id': 1000, 'message': _message(**overrides)}, adapter.bot)


async def _legacy_event(adapter: TelegramAdapter, **overrides):
    update = _update(adapter, **overrides)
    return await adapter.legacy_event_converter.target2yiri(update, adapter.bot, BOT_USERNAME)


def _whitelist(group_id: int = GROUP_ID) -> MessagePolicyRuntime:
    policy = schema.neutral_policy()
    policy['trigger']['access-control'] = {
        'mode': 'whitelist',
        'blacklist': [],
        'whitelist': [f'group_{group_id}'],
    }
    return MessagePolicyRuntime(SimpleNamespace(logger=Mock()), policy)


@pytest.mark.asyncio
@pytest.mark.parametrize('is_topic_message', [False, None])
async def test_non_forum_supergroup_reply_stays_on_the_group_whitelist(is_topic_message):
    """A reply in a non-forum supergroup uses the group session and is admitted."""
    adapter = _adapter()
    overrides = {} if is_topic_message is None else {'is_topic_message': is_topic_message}
    event = await _legacy_event(adapter, **overrides)
    legacy = LegacyTelegramAdapter.model_construct()

    # botmgr uses get_launcher_id when it returns a value, otherwise the group id.
    launcher_id = adapter.get_launcher_id(event) or event.group.id
    verdict = _whitelist().check_access('group', launcher_id, event.sender.id)

    assert adapter.get_launcher_id(event) is None
    assert legacy.get_launcher_id(event) is None
    assert launcher_id == GROUP_ID
    assert verdict.allowed, verdict.console_notice


@pytest.mark.asyncio
async def test_forum_topic_keeps_its_own_session():
    adapter = _adapter()
    event = await _legacy_event(
        adapter,
        chat={'id': GROUP_ID, 'type': 'supergroup', 'title': 'Example forum', 'is_forum': True},
        is_topic_message=True,
    )

    assert adapter.get_launcher_id(event) == f'{GROUP_ID}#{THREAD_ID}'
    assert LegacyTelegramAdapter.model_construct().get_launcher_id(event) == f'{GROUP_ID}#{THREAD_ID}'


@pytest.mark.asyncio
async def test_private_chat_topic_keeps_its_own_session():
    adapter = _adapter()
    event = await _legacy_event(
        adapter,
        chat={'id': SENDER_ID, 'type': 'private', 'first_name': 'Sender'},
        **{'from': {'id': SENDER_ID, 'is_bot': False, 'first_name': 'Sender'}},
        is_topic_message=True,
    )

    assert adapter.get_launcher_id(event) == f'{SENDER_ID}#{THREAD_ID}'


@pytest.mark.asyncio
async def test_non_topic_reply_is_quoted_without_message_thread_id():
    adapter = _adapter()
    update = _update(adapter, is_topic_message=False)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=901)))
    object.__setattr__(adapter, 'bot', bot)
    source = platform_events.MessageReceivedEvent(message_id=20, source_platform_object=update)
    chain = platform_message.MessageChain([platform_message.Plain(text='answer')])

    await adapter.reply_message(source, chain, quote_origin=True)

    kwargs = bot.send_message.await_args.kwargs
    assert kwargs['chat_id'] == GROUP_ID
    assert kwargs['reply_to_message_id'] == 20
    assert 'message_thread_id' not in kwargs


@pytest.mark.asyncio
async def test_forum_topic_reply_is_sent_into_the_topic():
    adapter = _adapter()
    update = _update(
        adapter,
        chat={'id': GROUP_ID, 'type': 'supergroup', 'title': 'Example forum', 'is_forum': True},
        is_topic_message=True,
    )
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=901)))
    object.__setattr__(adapter, 'bot', bot)
    source = platform_events.MessageReceivedEvent(message_id=20, source_platform_object=update)
    chain = platform_message.MessageChain([platform_message.Plain(text='answer')])

    await adapter.reply_message(source, chain, quote_origin=True)

    kwargs = bot.send_message.await_args.kwargs
    assert kwargs['message_thread_id'] == THREAD_ID
    assert kwargs['reply_to_message_id'] == 20
