"""Exercise Telegram Update dispatch, session selection and the serialized Bot API reply on loopback."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
import pytest
from telegram import Update
from telegram.ext import ApplicationBuilder

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.message_policy import schema
from langbot.pkg.message_policy.runtime import MessagePolicyRuntime
from langbot.pkg.platform.adapters.telegram import adapter as omni
from langbot.pkg.platform.botmgr import RuntimeBot
from langbot.pkg.platform.sources import telegram as legacy
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import events, message
from langbot_plugin.api.entities.builtin.provider.message import MessageChunk

pytestmark = pytest.mark.daily_journey


@pytest.fixture
async def telegram_peer(unused_tcp_port):
    """Record real SDK HTTP forms, without polling or a Telegram account."""
    sent = []

    async def handle(request):
        if request.match_info['action'] == 'getMe':
            result = {'id': 42, 'is_bot': True, 'first_name': 'Fixture', 'username': 'fixture_bot'}
        else:
            body = dict(await request.post())
            if request.match_info['action'] == 'sendDocument':
                document = body['document']
                body['document'] = (document.filename, document.file.read())
            sent.append((request.match_info['action'], body))
            if request.match_info['action'] == 'deleteMessage':
                return web.json_response({'ok': True, 'result': True})
            result = {
                'message_id': 100 + len(sent),
                'date': 1700000001,
                'chat': {'id': int(body['chat_id']), 'type': 'supergroup'},
                'text': body.get('text', ''),
            }
        return web.json_response({'ok': True, 'result': result})

    app = web.Application()
    app.router.add_post('/bot42:fixture/{action}', handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', unused_tcp_port).start()
        yield f'http://127.0.0.1:{unused_tcp_port}/bot', sent
    finally:
        await runner.cleanup()


def _update(bot, number, group, thread, topic):
    chat = {'id': group, 'type': 'supergroup', 'title': 'Service', 'is_forum': True}
    sender = {'id': 456, 'first_name': 'Alice', 'is_bot': False}
    root = {'chat': chat, 'from': sender, 'date': 1700000000, 'message_id': thread, 'text': 'root'}
    incoming = {
        **root,
        'message_id': number,
        'text': f'question {number}',
        'message_thread_id': thread,
        'is_topic_message': topic,
        'reply_to_message': root,
    }
    return Update.de_json({'update_id': number, 'message': incoming}, bot)


@pytest.mark.parametrize(
    'module',
    [
        pytest.param(legacy, id='legacy', marks=pytest.mark.contract('platform_delivery_legacy')),
        pytest.param(omni, id='omni', marks=pytest.mark.contract('platform_delivery_omni')),
    ],
)
async def test_group_quote_interleaved_with_topics(module, telegram_peer, monkeypatch):
    origin, sent = telegram_peer
    monkeypatch.setattr(module, 'ApplicationBuilder', lambda: ApplicationBuilder().base_url(origin))
    logger = AsyncMock(spec=AbstractEventLogger)
    adapter = module.TelegramAdapter({'token': '42:fixture', 'markdown_card': False}, logger)
    assert adapter.bot.base_url.startswith(origin)
    policy = schema.neutral_policy()
    policy['trigger']['access-control'] = {
        'mode': 'whitelist',
        'whitelist': ['group_-100123', 'group_-100789#8'],
        'blacklist': [],
    }
    decisions = []
    access = MessagePolicyRuntime(SimpleNamespace(), policy)

    # Replace only the downstream queue/Runner with a synchronous echo at the queue boundary.
    async def echo(*, launcher_type, launcher_id, sender_id, message_event, adapter, **kwargs):
        verdict = access.check_access(launcher_type.value, launcher_id, sender_id)
        decisions.append((str(launcher_id), verdict.allowed))
        if verdict.allowed:
            text = message_event.source_platform_object.message.text
            await adapter.reply_message(
                message_event, message.MessageChain([message.Plain(text=text)]), quote_origin=True
            )

    app = SimpleNamespace(
        msg_aggregator=SimpleNamespace(add_message=echo),
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock()),
    )
    entity = SimpleNamespace(uuid='fixture', workspace_uuid='test', adapter='telegram', enable=True)
    runtime = RuntimeBot(app, entity, adapter, logger, ExecutionContext('instance', 'test', 1))

    async def dispatch(event, source):
        if isinstance(event, events.MessageReceivedEvent):
            event = event.to_legacy_event()
        await runtime._handle_legacy_message_event(event, source)

    adapter.register_listener(events.GroupMessage if module is legacy else events.MessageReceivedEvent, dispatch)
    async with adapter.application:
        # A parent grant covers every topic without changing where the reply goes.
        # A topic-only grant excludes General, its siblings and the same ID in another group.
        for incoming in [
            (20, -100123, 7, False),
            (21, -100123, 7, True),
            (22, -100123, 8, True),
            (23, -100456, 8, True),
            (24, -100123, 8, False),
            (25, -100789, 8, True),
            (26, -100789, 7, True),
            (27, -100789, 8, False),
        ]:
            await adapter.application.process_update(_update(adapter.bot, *incoming))

    logger.error.assert_not_awaited()
    assert decisions == [
        ('-100123', True),
        ('-100123#7', True),
        ('-100123#8', True),
        ('-100456#8', False),
        ('-100123', True),
        ('-100789#8', True),
        ('-100789#7', False),
        ('-100789', False),
    ]
    replies = [
        (20, '-100123', None),
        (21, '-100123', '7'),
        (22, '-100123', '8'),
        (24, '-100123', None),
        (25, '-100789', '8'),
    ]
    for (method, body), (number, group, thread) in zip(sent, replies, strict=True):
        assert method == 'sendMessage'
        assert body['chat_id'] == group
        assert body.get('message_thread_id') == thread
        assert body['text'] == f'question {number}'
        assert json.loads(body['reply_parameters'])['message_id'] == number


@pytest.mark.contract('platform_delivery_omni')
async def test_file_only_reply_replaces_placeholder_in_original_topic(telegram_peer, monkeypatch):
    origin, sent = telegram_peer
    monkeypatch.setattr(omni, 'ApplicationBuilder', lambda: ApplicationBuilder().base_url(origin))
    adapter = omni.TelegramAdapter(
        {'token': '42:fixture', 'enable-stream-reply': True, 'markdown_card': False},
        AsyncMock(spec=AbstractEventLogger),
    )
    assert adapter.bot.base_url.startswith(origin)
    event = events.MessageReceivedEvent(
        message_id=20, source_platform_object=_update(adapter.bot, 20, -100123, 7, True)
    )
    files = message.MessageChain([message.File(name='answer.txt', base64='data:text/plain;base64,b2s=')])
    async with adapter.application:
        await adapter.create_message_card('answer', event)
        final = MessageChunk(role='assistant', resp_message_id='answer', msg_sequence=1, is_final=True)
        await adapter.reply_message_chunk(event, final, files, quote_origin=True, is_final=True)

    assert [action for action, _ in sent] == ['sendMessage', 'sendDocument', 'deleteMessage']
    assert all(body['chat_id'] == '-100123' for _, body in sent)
    (_, placeholder), (_, document), (_, deletion) = sent
    assert placeholder['message_thread_id'] == document['message_thread_id'] == '7'
    assert document['document'] == ('answer.txt', b'ok')
    assert json.loads(document['reply_parameters'])['message_id'] == 20
    assert deletion['message_id'] == '101'
    assert 'answer' not in adapter.msg_stream_id
