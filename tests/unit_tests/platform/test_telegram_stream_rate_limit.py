"""A skipped Telegram preview must not turn a placeholder into visible content."""

import datetime

import pytest
import telegram

from langbot.pkg.platform.adapters.telegram.adapter import TelegramAdapter
from langbot_plugin.api.entities.builtin.platform.events import MessageReceivedEvent
from langbot_plugin.api.entities.builtin.platform.message import File, MessageChain, Plain
from langbot_plugin.api.entities.builtin.provider.message import MessageChunk


class LimitedChat:
    def __init__(self):
        self.chat = telegram.Chat(123, 'private')
        self.messages = {}
        self.limited = False

    async def send_message(self, *, chat_id, text):
        msg = telegram.Message(901, datetime.datetime.now(datetime.UTC), self.chat, text=text)
        self.messages[chat_id, msg.id] = text
        return msg

    async def edit_message_text(self, *, chat_id, message_id, text):
        if text == 'limited':
            self.limited = True
            raise telegram.error.RetryAfter(2)
        self.messages[chat_id, message_id] = text

    async def delete_message(self, *, chat_id, message_id):
        del self.messages[chat_id, message_id]

    async def send_document(self, *, chat_id, document):
        msg = telegram.Message(902, datetime.datetime.now(datetime.UTC), self.chat)
        self.messages[chat_id, msg.id] = document.filename
        return msg


@pytest.mark.parametrize(
    'preview, final, expected',
    [
        (False, [], {}),
        (False, [File(name='result.txt', base64='b2s=')], {(123, 902): 'result.txt'}),
        (True, [], {(123, 901): 'preview'}),
        (False, [Plain(text='answer')], {(123, 901): 'answer'}),
    ],
    ids=['empty', 'attachment', 'keep-preview', 'deliver-answer'],
)
async def test_rate_limited_preview_preserves_only_delivered_content(preview, final, expected):
    bot = LimitedChat()
    adapter = TelegramAdapter.model_construct(bot=bot, config={'enable-stream-reply': True}, msg_stream_id={})
    incoming = telegram.Message(88, datetime.datetime.now(datetime.UTC), bot.chat, text='question')
    source = MessageReceivedEvent(message_id=88, source_platform_object=telegram.Update(1, message=incoming))
    await adapter.create_message_card('stream', source)

    async def deliver(sequence, parts, done=False):
        chunk = MessageChunk(role='assistant', resp_message_id='stream', msg_sequence=sequence, is_final=done)
        await adapter.reply_message_chunk(source, chunk, MessageChain(parts), is_final=done)

    if preview:
        await deliver(1, [Plain(text='preview')])
    await deliver(9, [Plain(text='limited')])
    assert bot.limited
    await deliver(10, final, done=True)
    assert bot.messages == expected
