"""Offline regressions for the legacy platform adapter boundaries."""

import traceback
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call

import aiohttp
import pytest
from telegram import Bot
from telegram.ext import Application, CallbackQueryHandler, MessageHandler

from langbot.pkg.platform.sources import slack, telegram, wecombot
from langbot.pkg.utils import httpclient
from langbot.pkg.utils.outbound_url import UnsafeOutboundUrlError
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import events, message


def stub_downloads(monkeypatch, *responses):
    replies = iter(responses)

    @asynccontextmanager
    async def get(*args, **kwargs):
        yield next(replies)

    session = SimpleNamespace(get=Mock(side_effect=get))
    monkeypatch.setattr(httpclient, 'get_session', lambda **kwargs: session)
    return session.get


def response(status=200, headers=None, chunks=()):
    async def iter_chunked(size):
        for chunk in chunks:
            yield chunk

    return SimpleNamespace(status=status, headers=headers or {}, content=SimpleNamespace(iter_chunked=iter_chunked))


@pytest.mark.parametrize('socket_mode,secret', [(True, ''), (True, 'configured'), (False, 'configured')])
async def test_slack_ingress_follows_config_before_connection(socket_mode, secret):
    adapter = slack.SlackAdapter(
        {'socket_mode': socket_mode, 'app_token': 'app', 'bot_token': 'private-token', 'signing_secret': secret},
        Mock(spec=AbstractEventLogger),
    )
    assert adapter.bot_account_id == 'SlackBot'
    req = object()
    adapter.bot.handle_unified_webhook = AsyncMock(return_value='verified')
    result = await adapter.handle_unified_webhook('bot', '', req)
    if socket_mode:
        assert result[1] == 409
        adapter.bot.handle_unified_webhook.assert_not_awaited()
    else:
        assert result == 'verified'
        adapter.bot.handle_unified_webhook.assert_awaited_once_with(req)


async def test_slack_listener_error_omits_message_body():
    logger = Mock(spec=AbstractEventLogger)
    adapter = slack.SlackAdapter({'bot_token': 'bot', 'signing_secret': 'secret'}, logger)
    listener = AsyncMock(side_effect=ValueError('private-message'))
    adapter.register_listener(events.FriendMessage, listener)
    await adapter.bot.handle_payload({'event': {'channel_type': 'im', 'type': 'message', 'ts': '1', 'user': 'U1'}})
    listener.assert_awaited_once()
    logger.error.assert_awaited_once()
    assert 'private-message' not in str(logger.error.await_args)


@pytest.mark.parametrize('first_host,authenticated', [('files.slack.com', True), ('cdn.example', False)])
async def test_slack_image_credentials_and_redirect(monkeypatch, first_host, authenticated):
    monkeypatch.setattr('socket.getaddrinfo', lambda *args: [(None, None, None, None, ('8.8.8.8', 443))])
    get = stub_downloads(
        monkeypatch,
        response(302, {'Location': 'https://cdn.example/asset'}),
        response(headers={'Content-Type': 'image/png'}, chunks=[b'abc']),
    )
    chain = await slack.SlackMessageConverter.target2yiri(
        'caption', '1', f'https://{first_host}/image', SimpleNamespace(bot_token='private-token')
    )
    assert chain[1].base64 == 'data:image/png;base64,YWJj'
    first, second = get.call_args_list
    assert first.kwargs['headers'] == ({'Authorization': 'Bearer private-token'} if authenticated else {})
    assert second.kwargs['headers'] == {}
    assert all(req.kwargs['allow_redirects'] is False for req in (first, second))


async def test_slack_legacy_image_keeps_original_size_limit(monkeypatch):
    monkeypatch.setattr(httpclient, 'DEFAULT_REMOTE_BODY_LIMIT', 3)
    stub_downloads(monkeypatch, response(chunks=[b'abc', b'd']))
    with pytest.raises(httpclient.RemoteResponseTooLargeError):
        await slack.SlackMessageConverter.target2yiri(
            'caption', '1', 'https://8.8.8.8/image', SimpleNamespace(bot_token='')
        )


async def convert_document(url):
    chain = message.MessageChain([message.File(name='report', url=url)])
    return await telegram.TelegramMessageConverter.yiri2target(chain, None)


@pytest.mark.parametrize('redirect', [False, True])
async def test_telegram_document_validates_each_destination(monkeypatch, redirect):
    public = 'https://8.8.8.8/report'
    private = 'https://127.0.0.1/report'
    get = stub_downloads(monkeypatch, response(302, {'Location': private}))
    with pytest.raises(UnsafeOutboundUrlError):
        await convert_document(public if redirect else private)
    assert get.call_args_list == ([call(public, allow_redirects=False)] if redirect else [])


@pytest.mark.parametrize('tail', [b'', b'd'])
async def test_telegram_document_checks_stream_limit_after_public_redirect(monkeypatch, tail):
    monkeypatch.setattr(telegram, '_MAX_TELEGRAM_MEDIA_BYTES', 3)
    get = stub_downloads(monkeypatch, response(307, {'Location': '/next'}), response(chunks=[b'abc', tail]))
    if tail:
        with pytest.raises(httpclient.RemoteResponseTooLargeError):
            await convert_document('https://8.8.8.8/report')
    else:
        assert await convert_document('https://8.8.8.8/report') == [
            {'type': 'document', 'document': b'abc', 'filename': 'report'}
        ]
    assert get.call_args_list[-1] == call('https://8.8.8.8/next', allow_redirects=False)


@pytest.mark.parametrize(
    'replies,reason',
    [
        ([response(403, chunks=[b'private-response'])], 'HTTP 403'),
        ([response(302)], 'no location'),
        ([response(302, {'Location': '/same'})] * 10, 'redirect limit'),
    ],
)
async def test_telegram_document_stops_on_http_failure(monkeypatch, replies, reason):
    get = stub_downloads(monkeypatch, *replies)
    with pytest.raises(ValueError, match=reason):
        await convert_document('https://8.8.8.8/report')
    assert get.call_count == len(replies)


@pytest.mark.parametrize('kind', ['photo', 'voice', 'document'])
async def test_telegram_file_http_error_hides_token_and_skips_body(monkeypatch, kind):
    url = 'https://api.telegram.org/file/botprivate-token/file'
    media = SimpleNamespace(
        get_file=AsyncMock(return_value=SimpleNamespace(file_path=url)), mime_type=None, file_name='file', file_size=1
    )
    msg = SimpleNamespace(text=None, caption=None, photo=[], voice=None, document=None)
    setattr(msg, kind, [media] if kind == 'photo' else media)
    error = aiohttp.ClientResponseError(SimpleNamespace(real_url=url), (), status=404)
    stub_downloads(monkeypatch, SimpleNamespace(raise_for_status=Mock(side_effect=error)))
    with pytest.raises(ValueError, match='HTTP 404') as caught:
        await telegram.TelegramMessageConverter.target2yiri(msg, None, 'bot')
    assert 'private-token' not in ''.join(traceback.format_exception(caught.value))


@pytest.fixture
def telegram_adapter(monkeypatch):
    app = MagicMock(spec=Application)
    app.bot = Mock(spec=Bot)
    builder = MagicMock()
    builder.return_value.token.return_value.build.return_value = app
    monkeypatch.setattr(telegram, 'ApplicationBuilder', builder)
    adapter = telegram.TelegramAdapter({'token': 'token'}, Mock(spec=AbstractEventLogger))
    handlers = {type(args.args[0]): args.args[0].callback for args in app.add_handler.call_args_list}
    return adapter, handlers


async def test_telegram_message_handler_ignores_senderless_updates_and_logs_safe_failure(telegram_adapter, monkeypatch):
    adapter, handlers = telegram_adapter
    convert = AsyncMock(side_effect=RuntimeError('private-message'))
    monkeypatch.setattr(telegram.TelegramEventConverter, 'target2yiri', convert)
    handle = handlers[MessageHandler]
    for msg in (None, SimpleNamespace(from_user=None), SimpleNamespace(from_user=SimpleNamespace(is_bot=True))):
        await handle(SimpleNamespace(message=msg), None)
    convert.assert_not_awaited()
    await handle(SimpleNamespace(message=SimpleNamespace(from_user=SimpleNamespace(is_bot=False))), None)
    convert.assert_awaited_once()
    adapter.logger.error.assert_awaited_once()
    assert 'private-message' not in str(adapter.logger.error.await_args)


async def test_telegram_query_acknowledgement_and_redaction(telegram_adapter):
    adapter, handlers = telegram_adapter
    handle = handlers[CallbackQueryHandler]
    query = SimpleNamespace(data='[]', answer=AsyncMock())
    await handle(SimpleNamespace(callback_query=query), None)
    adapter.logger.error.assert_not_awaited()
    query.data = '{"f":1,"s":"private-session"}'
    await handle(SimpleNamespace(callback_query=query), None)
    adapter.logger.warning.assert_awaited_once()
    assert 'private-session' not in str(adapter.logger.warning.await_args)
    query.answer.side_effect = RuntimeError('private-token')
    await handle(SimpleNamespace(callback_query=query), None)
    assert query.answer.await_count == 3
    adapter.logger.error.assert_awaited_once()
    assert 'private-token' not in str(adapter.logger.error.await_args)


@pytest.mark.parametrize('polling,running', [(False, False), (True, False), (True, True), (False, True)])
async def test_telegram_shutdown_releases_initialized_and_partially_started_app(polling, running):
    calls = Mock()
    for name in ('stop_polling', 'stop_app', 'shutdown'):
        calls.attach_mock(AsyncMock(), name)
    app = SimpleNamespace(
        updater=SimpleNamespace(running=polling, stop=calls.stop_polling),
        running=running,
        stop=calls.stop_app,
        shutdown=calls.shutdown,
    )
    adapter = telegram.TelegramAdapter.model_construct(application=app, logger=AsyncMock(), msg_stream_id={'one': 1})
    assert await adapter.kill()
    expected = ([call.stop_polling()] if polling else []) + ([call.stop_app()] if running else [])
    assert calls.mock_calls == [*expected, call.shutdown()]
    assert adapter.msg_stream_id == {}


async def test_wecom_callback_error_does_not_print_or_log_payload(capsys):
    logger = AsyncMock()
    converter = SimpleNamespace(target2yiri=AsyncMock(side_effect=ValueError('private-message')))
    adapter = wecombot.WecomBotAdapter.model_construct(logger=logger, event_converter=converter)
    await adapter.on_message(object())
    logger.error.assert_awaited_once()
    captured = capsys.readouterr()
    assert 'private-message' not in str(logger.error.await_args) + captured.out + captured.err


async def test_wecom_form_logs_keep_tokens_and_payload_private():
    logger = AsyncMock()
    adapter = wecombot.WecomBotAdapter.model_construct(logger=logger, config={})
    session = SimpleNamespace(pending_form={'form_token': 'private-form'}, user_id='U1', chat_id='')
    event = {'template_card_event': {'card_type': 'multiple_interaction', 'detail': 'private-body'}}
    await adapter._on_card_action(session, 'private-action', 'task', event)
    logger.warning.assert_awaited_once()
    assert 'private-' not in str(logger.mock_calls)


@pytest.mark.parametrize('enqueue_fails', [False, True])
async def test_wecom_selected_values_reach_workflow_but_not_logs(enqueue_fails):
    enqueue = AsyncMock(side_effect=ValueError('private-error') if enqueue_fails else None)
    ap = SimpleNamespace(platform_mgr=SimpleNamespace(bots=[]), query_pool=SimpleNamespace(add_query=enqueue))
    logger = AsyncMock()
    adapter = wecombot.WecomBotAdapter.model_construct(logger=logger, config={}, ap=ap)
    form = {
        'form_token': 'private-form',
        'actions': [{'id': 'private-action', 'title': 'Submit'}],
        'input_defs': [{'output_variable_name': 'field'}],
    }
    session = SimpleNamespace(pending_form=form, chat_id='', user_id='U1')
    await adapter._on_card_action(
        session, '', 'task', {'template_card_event': {'card_type': 'multiple_interaction', 'field': 'private-value'}}
    )
    enqueue.assert_awaited_once()
    action = enqueue.await_args.kwargs['variables']['_dify_form_action']
    assert action['inputs'] == {'field': 'private-value'}
    assert action['form_token'] == 'private-form'
    assert action['action_id'] == 'private-action'
    assert 'private-' not in str(logger.mock_calls)


@pytest.mark.parametrize('send_fails', [False, True])
async def test_wecom_synthetic_card_keeps_form_out_of_delivery_logs(send_fails):
    bot = SimpleNamespace(send_template_card=AsyncMock(side_effect=ValueError('private-body') if send_fails else None))
    logger = AsyncMock()
    adapter = wecombot.WecomBotAdapter.model_construct(logger=logger, bot=bot, config={})
    source = SimpleNamespace(sender=SimpleNamespace(id='U1'))
    form = SimpleNamespace(_form_data={'form_token': 'private-form', 'actions': [{'id': 'go', 'title': 'Go'}]})
    result = await adapter._handle_synthetic_chunk(source, form, '', True, True)
    bot.send_template_card.assert_awaited_once()
    assert result['stream'] is (not send_fails)
    assert 'private-' not in str(logger.mock_calls)
