"""Ordinary supergroup replies are not forum topics.

Telegram sets ``message_thread_id`` on a reply in a normal supergroup to the
root message of that reply thread. ``is_topic_message`` is true only for a
topic in a forum supergroup or in a private chat with topic mode enabled.
"""

from __future__ import annotations

import base64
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
from langbot.pkg.platform.adapters.telegram.interaction import interaction_event_from_update
from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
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

    await adapter.create_message_card('card', source)
    assert bot.send_message.await_args.kwargs['text'] == 'Thinking...'
    assert 'message_thread_id' not in bot.send_message.await_args.kwargs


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


def _channel_post() -> dict:
    return {
        'message_id': THREAD_ID,
        'date': int(datetime.datetime.now(datetime.UTC).timestamp()),
        'chat': {'id': GROUP_ID, 'type': 'supergroup', 'title': 'Example discussion'},
        'sender_chat': {'id': GROUP_ID, 'type': 'channel', 'title': 'Example channel'},
        'is_automatic_forward': True,
        'text': 'channel post',
    }


def _mock_bot(adapter: TelegramAdapter) -> SimpleNamespace:
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=901)),
        send_photo=AsyncMock(return_value=SimpleNamespace(message_id=902)),
        send_document=AsyncMock(return_value=SimpleNamespace(message_id=903)),
    )
    object.__setattr__(adapter, 'bot', bot)
    return bot


def _received(update: telegram.Update) -> platform_events.MessageReceivedEvent:
    return platform_events.MessageReceivedEvent(message_id=20, source_platform_object=update)


@pytest.mark.asyncio
async def test_direct_channel_comment_keeps_the_thread_on_every_send_path():
    """A comment whose parent is the automatic channel forward stays in that thread."""
    adapter = _adapter()
    update = _update(adapter, reply_to_message=_channel_post(), is_topic_message=False)
    event = await adapter.legacy_event_converter.target2yiri(update, adapter.bot, BOT_USERNAME)
    legacy = LegacyTelegramAdapter.model_construct()

    assert adapter.get_launcher_id(event) == f'{GROUP_ID}#{THREAD_ID}'
    assert legacy.get_launcher_id(event) == f'{GROUP_ID}#{THREAD_ID}'

    bot = _mock_bot(adapter)
    source = _received(update)
    text = platform_message.MessageChain([platform_message.Plain(text='answer')])
    await adapter.reply_message(source, text, quote_origin=False)
    assert bot.send_message.await_args.kwargs['message_thread_id'] == THREAD_ID
    assert 'reply_to_message_id' not in bot.send_message.await_args.kwargs

    await adapter.create_message_card('card', source)
    assert bot.send_message.await_args.kwargs['text'] == 'Thinking...'
    assert bot.send_message.await_args.kwargs['message_thread_id'] == THREAD_ID

    adapter.msg_stream_id['stream'] = ('group', None, False)
    chunk = SimpleNamespace(resp_message_id='stream', msg_sequence=1, tool_calls=None)
    await adapter.reply_message_chunk(source, chunk, text, is_final=False)
    assert bot.send_message.await_args.kwargs['message_thread_id'] == THREAD_ID

    image = 'data:image/png;base64,' + base64.b64encode(b'image-bytes').decode()
    await adapter.reply_message(
        source,
        platform_message.MessageChain([platform_message.Image(base64=image)]),
        quote_origin=False,
    )
    assert bot.send_photo.await_args.kwargs['message_thread_id'] == THREAD_ID

    await adapter.reply_message(
        source,
        platform_message.MessageChain(
            [platform_message.File(name='note.txt', base64=base64.b64encode(b'file-bytes').decode())]
        ),
        quote_origin=False,
    )
    assert bot.send_document.await_args.kwargs['message_thread_id'] == THREAD_ID

    legacy_bot = _mock_bot(LegacyTelegramAdapter.model_construct(config={'markdown_card': False}))
    legacy_adapter = LegacyTelegramAdapter.model_construct(bot=legacy_bot, config={'markdown_card': False})
    await legacy_adapter.reply_message(event, text, quote_origin=False)
    assert legacy_bot.send_message.await_args.kwargs['message_thread_id'] == THREAD_ID

    callback = interaction_event_from_update(
        SimpleNamespace(
            callback_query=SimpleNamespace(
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=GROUP_ID, type='supergroup'),
                    message_thread_id=THREAD_ID,
                    is_topic_message=False,
                    reply_to_message=SimpleNamespace(
                        is_automatic_forward=True,
                        sender_chat=SimpleNamespace(type='channel'),
                    ),
                ),
                from_user=SimpleNamespace(id=SENDER_ID),
            )
        ),
        {'callback_token': 'token', 'action_ref': 0},
    )
    assert callback.target_id == f'{GROUP_ID}#{THREAD_ID}'


@pytest.mark.asyncio
async def test_nested_comment_is_not_distinguishable_from_an_ordinary_reply():
    """Bot API omits further reply_to_message, so a reply to another comment drops the thread."""
    adapter = _adapter()
    event = await _legacy_event(
        adapter,
        reply_to_message={
            'message_id': THREAD_ID,
            'date': int(datetime.datetime.now(datetime.UTC).timestamp()),
            'chat': {'id': GROUP_ID, 'type': 'supergroup', 'title': 'Example discussion'},
            'from': {'id': SENDER_ID, 'is_bot': False, 'first_name': 'Sender'},
            'text': 'another comment',
        },
        is_topic_message=False,
    )

    assert adapter.get_launcher_id(event) is None
    assert LegacyTelegramAdapter.model_construct().get_launcher_id(event) is None


@pytest.mark.asyncio
async def test_forum_general_reply_drops_the_thread_id():
    adapter = _adapter()
    forum = {'id': GROUP_ID, 'type': 'supergroup', 'title': 'Example forum', 'is_forum': True}
    event = await _legacy_event(adapter, chat=forum, is_topic_message=False)
    assert adapter.get_launcher_id(event) is None

    update = _update(adapter, chat=forum, is_topic_message=False)
    bot = _mock_bot(adapter)
    await adapter.reply_message(
        _received(update),
        platform_message.MessageChain([platform_message.Plain(text='answer')]),
        quote_origin=False,
    )
    assert 'message_thread_id' not in bot.send_message.await_args.kwargs


@pytest.mark.asyncio
async def test_private_non_topic_thread_stays_on_the_person():
    adapter = _adapter()
    event = await _legacy_event(
        adapter,
        chat={'id': SENDER_ID, 'type': 'private', 'first_name': 'Sender'},
        **{'from': {'id': SENDER_ID, 'is_bot': False, 'first_name': 'Sender'}},
        is_topic_message=False,
    )

    assert adapter.get_launcher_id(event) is None


@pytest.mark.asyncio
async def test_edited_topic_message_keeps_the_thread_id():
    adapter = _adapter()
    forum = {'id': GROUP_ID, 'type': 'supergroup', 'title': 'Example forum', 'is_forum': True}
    update = telegram.Update.de_json(
        {'update_id': 1001, 'edited_message': _message(chat=forum, is_topic_message=True)},
        adapter.bot,
    )
    event = platform_events.GroupMessage(
        sender=platform_entities.GroupMember(
            id=SENDER_ID,
            member_name='Sender',
            permission=platform_entities.Permission.Member,
            group=platform_entities.Group(
                id=GROUP_ID,
                name='Example forum',
                permission=platform_entities.Permission.Member,
            ),
            special_title='',
        ),
        message_chain=platform_message.MessageChain([]),
        source_platform_object=update,
    )

    assert adapter.get_launcher_id(event) == f'{GROUP_ID}#{THREAD_ID}'
    assert LegacyTelegramAdapter.model_construct().get_launcher_id(event) == f'{GROUP_ID}#{THREAD_ID}'

    bot = _mock_bot(adapter)
    await adapter.reply_message(
        platform_events.MessageReceivedEvent(message_id=20, source_platform_object=update),
        platform_message.MessageChain([platform_message.Plain(text='answer')]),
        quote_origin=True,
    )
    assert bot.send_message.await_args.kwargs['message_thread_id'] == THREAD_ID
    assert bot.send_message.await_args.kwargs['reply_to_message_id'] == 20


@pytest.mark.asyncio
async def test_reply_to_anonymous_group_admin_is_not_a_channel_comment():
    adapter = _adapter()
    event = await _legacy_event(
        adapter,
        reply_to_message={
            'message_id': THREAD_ID,
            'date': int(datetime.datetime.now(datetime.UTC).timestamp()),
            'chat': {'id': GROUP_ID, 'type': 'supergroup', 'title': 'Example group'},
            'sender_chat': {'id': GROUP_ID, 'type': 'supergroup', 'title': 'Example group'},
            'text': 'admin',
        },
        is_topic_message=False,
    )

    assert adapter.get_launcher_id(event) is None
