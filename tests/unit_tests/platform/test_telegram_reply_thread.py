"""Exercise Telegram topic routing beyond ordinary and forum group replies (#3517)."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import telegram

from langbot.pkg.platform.adapters.telegram.adapter import TelegramAdapter
from langbot.pkg.platform.adapters.telegram.interaction import interaction_event_from_update
from langbot.pkg.platform.sources.telegram import TelegramAdapter as LegacyTelegramAdapter
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message

GROUP = {'id': -100123, 'type': 'supergroup', 'title': 'Discussion'}
SENDER = {'id': 456, 'is_bot': False, 'first_name': 'Sender'}
CHANNEL = {'id': -100789, 'type': 'channel', 'title': 'Announcements'}


@pytest.fixture(params=[LegacyTelegramAdapter, TelegramAdapter], ids=['legacy', 'omni'])
def adapter(request):
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=901)),
        send_photo=AsyncMock(return_value=SimpleNamespace(message_id=902)),
        send_document=AsyncMock(return_value=SimpleNamespace(message_id=903)),
    )
    return request.param.model_construct(bot=bot, config={}, msg_stream_id={}, seq=1, listeners={})


def _update(*, edited=False, **fields):
    message = {
        'message_id': 20,
        'message_thread_id': 7,
        'date': 1700000000,
        'chat': GROUP,
        'from': SENDER,
        'text': 'reply',
        **fields,
    }
    key = 'edited_message' if edited else 'message'
    return telegram.Update.de_json({'update_id': 1000, key: message}, None)


async def _received(adapter, update):
    event = await adapter.event_converter.target2yiri(update, adapter.bot, 'test_bot')
    if isinstance(event, platform_events.MessageReceivedEvent):
        if not update.message.is_topic_message:
            # A channel discussion can route to a thread without becoming an EBA forum topic.
            assert event.thread_id is None
        event = event.to_legacy_event()
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize('topic', [False, True])
async def test_private_reply_uses_only_a_real_topic(adapter, topic):
    update = _update(chat={'id': 456, 'type': 'private', 'first_name': 'Sender'}, is_topic_message=topic)
    event = await _received(adapter, update)
    assert adapter.get_launcher_id(event) == ('456#7' if topic else None)
    await adapter.reply_message(event, platform_message.MessageChain([platform_message.Plain(text='answer')]))
    args = adapter.bot.send_message.await_args.kwargs
    assert args['chat_id'] == 456
    assert args.get('message_thread_id') == (7 if topic else None)


@pytest.mark.asyncio
@pytest.mark.parametrize('root', [{'is_automatic_forward': True}, {'sender_chat': CHANNEL}], ids=['forward', 'channel'])
async def test_direct_channel_comment_keeps_thread_on_every_send_path(adapter, root):
    parent = {'message_id': 7, 'date': 1700000000, 'chat': GROUP, 'text': 'announcement', **root}
    update = _update(reply_to_message=parent)
    event = await _received(adapter, update)
    assert adapter.get_launcher_id(event) == '-100123#7'

    image = 'data:image/png;base64,' + base64.b64encode(b'image-bytes').decode()
    await adapter.reply_message(
        event,
        platform_message.MessageChain(
            [
                platform_message.Plain(text='answer'),
                platform_message.Image(base64=image),
                platform_message.File(name='note.txt', base64=base64.b64encode(b'file-bytes').decode()),
            ]
        ),
    )
    for send in (adapter.bot.send_message, adapter.bot.send_photo, adapter.bot.send_document):
        send.assert_awaited_once()
        assert send.await_args.kwargs['chat_id'] == GROUP['id']
        assert send.await_args.kwargs['message_thread_id'] == 7
        assert 'reply_to_message_id' not in send.await_args.kwargs

    await adapter.create_message_card('card', event)
    adapter.msg_stream_id['stream'] = ('group', None, False)
    chunk = SimpleNamespace(resp_message_id='stream', msg_sequence=1, tool_calls=None)
    await adapter.reply_message_chunk(
        event, chunk, platform_message.MessageChain([platform_message.Plain(text='text')])
    )
    _, card, stream = adapter.bot.send_message.await_args_list
    assert card.kwargs['text'] == 'Thinking...'
    assert card.kwargs['message_thread_id'] == stream.kwargs['message_thread_id'] == 7

    if isinstance(adapter, TelegramAdapter):
        query = SimpleNamespace(message=update.message, from_user=update.message.from_user)
        callback = interaction_event_from_update(SimpleNamespace(callback_query=query), {'callback_token': 'token'})
        assert callback.target_id == '-100123#7'


@pytest.mark.asyncio
@pytest.mark.parametrize('sender', [{'from': SENDER}, {'sender_chat': GROUP}], ids=['nested', 'anonymous-admin'])
async def test_reply_without_visible_channel_post_stays_on_group(adapter, sender):
    parent = {'message_id': 15, 'date': 1700000000, 'chat': GROUP, 'text': 'another comment', **sender}
    event = await _received(adapter, _update(reply_to_message=parent))
    assert adapter.get_launcher_id(event) is None

    adapter.msg_stream_id['stream'] = ('group', None, False)
    chunk = SimpleNamespace(resp_message_id='stream', msg_sequence=1, tool_calls=None)
    text = platform_message.MessageChain([platform_message.Plain(text='answer')])
    await adapter.reply_message_chunk(event, chunk, text, is_final=True)
    adapter.bot.send_message.assert_awaited_once()
    assert 'message_thread_id' not in adapter.bot.send_message.await_args.kwargs


@pytest.mark.asyncio
async def test_edited_topic_message_keeps_thread_and_quote(adapter):
    fields = {'chat': {**GROUP, 'is_forum': True}, 'is_topic_message': True}
    event = await _received(adapter, _update(**fields))
    event.source_platform_object = _update(edited=True, edit_date=1700000001, **fields)
    assert adapter.get_launcher_id(event) == '-100123#7'
    await adapter.reply_message(
        event, platform_message.MessageChain([platform_message.Plain(text='answer')]), quote_origin=True
    )
    args = adapter.bot.send_message.await_args.kwargs
    assert args['message_thread_id'] == 7
    assert args['reply_to_message_id'] == 20


@pytest.mark.asyncio
@pytest.mark.parametrize('topic', [False, True])
async def test_legacy_form_buttons_follow_the_reply_topic(topic):
    bot = SimpleNamespace(send_message=AsyncMock())
    adapter = LegacyTelegramAdapter.model_construct(bot=bot, config={})
    event = await _received(adapter, _update(chat={**GROUP, 'is_forum': topic}, is_topic_message=topic))
    await adapter._send_form_action_buttons(event, {'actions': [{'id': 'approve', 'title': 'Approve'}]})
    args = bot.send_message.await_args.kwargs
    assert args['reply_markup'].inline_keyboard[0][0].text == 'Approve'
    assert args.get('message_thread_id') == (7 if topic else None)
