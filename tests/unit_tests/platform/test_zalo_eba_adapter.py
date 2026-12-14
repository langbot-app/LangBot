import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import aiohttp
import pytest

from langbot.pkg.discover.engine import ComponentDiscoveryEngine
from langbot.pkg.platform.adapters.zalo import ZaloAdapter
from langbot.pkg.platform.adapters.zalo.client import ZaloError
from langbot.pkg.platform.adapters.zalo.event_converter import ZaloEventConverter
from langbot.pkg.platform.adapters.zalo.platform_api import PLATFORM_API_MAP
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import events, message as msg
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError


def update(group=False, **fields):
    return {
        'event_name': 'message.text.received',
        'message': {
            'date': 1724000000000,
            'message_id': 'msg1',
            'from': {'id': 'user', 'display_name': 'Mai'},
            'chat': {'id': 'chat', 'chat_type': 'GROUP' if group else 'PRIVATE'},
            'text': ' hello\n@My Bot hi ',
            **fields,
        },
    }


@pytest.fixture
def bot():
    return ZaloAdapter({'token': '99:secret'}, Mock(spec=AbstractEventLogger))


def test_manifest_and_discovery(bot):
    manifest = ComponentDiscoveryEngine(None).load_component_manifest('pkg/platform/adapters/zalo/manifest.yaml')
    assert manifest.get_python_component_class() is ZaloAdapter
    spec = manifest.spec
    assert spec['config'][0]['login_platform'] == 'zalo'
    assert spec['supported_events'] == bot.get_supported_events()
    assert spec['supported_apis']['required'] + spec['supported_apis']['optional'] == bot.get_supported_apis()
    assert {item['action'] for item in spec['platform_specific_apis']} == set(PLATFORM_API_MAP)


@pytest.mark.asyncio
async def test_inbound_media_and_mentions(bot):
    raw = update(True, text='', caption='@My Bot hello', photo_url='https://example.org/pic')
    raw['event_name'] = 'message.image.received'
    event = await ZaloEventConverter.target2yiri(raw, '99', 'My Bot')
    assert event.source_platform_object is raw
    assert await bot.event_converter.yiri2target(event) is raw
    assert event.chat_id == event.group.id == 'chat'
    assert event.sender.nickname == 'Mai'
    source, image, at, text = event.message_chain
    assert source.id == 'msg1' and source.time.timestamp() == 1724000000
    assert image.url == 'https://example.org/pic'
    assert at.target == '99' and text.text == ' hello'
    raw = update(text='')
    raw['event_name'] = 'message.unsupported.received'
    assert msg.Unknown in (await ZaloEventConverter.target2yiri(raw, '99', '')).message_chain
    for sender in ({'id': '99'}, {'id': 'x', 'is_bot': True}):
        assert await ZaloEventConverter.target2yiri(update(**{'from': sender}), '99', '') is None


@pytest.mark.asyncio
async def test_dispatch_polling_dedup_and_legacy(bot):
    broad, specific, legacy = AsyncMock(), AsyncMock(), AsyncMock()
    bot.register_listener(events.EBAEvent, broad)
    bot.register_listener(events.MessageReceivedEvent, specific)
    bot.register_listener(events.FriendMessage, legacy)
    bot.client.call = AsyncMock(
        side_effect=[{'id': '99', 'account_name': 'My Bot'}, update(), update(), ZaloError('getUpdates', 401)]
    )
    with pytest.raises(ZaloError):
        await bot.run_async()
    assert bot.client.call.await_args_list[1] == call('getUpdates', timeout='30')
    specific.assert_awaited_once()
    broad.assert_not_awaited()
    legacy.assert_not_awaited()
    event = specific.await_args.args[0]
    assert event.message_chain[1].text == ' hello\n@My Bot hi '
    bot.unregister_listener(events.MessageReceivedEvent, specific)
    bot.unregister_listener(events.EBAEvent, broad)
    await bot._dispatch(update(message_id='second'))
    legacy.assert_awaited_once()
    assert legacy.await_args.args[0].sender.id == 'user'


@pytest.mark.asyncio
@pytest.mark.parametrize('group', [True, False])
async def test_reply_and_send(bot, group):
    event = await ZaloEventConverter.target2yiri(update(group), '99', 'My Bot')
    ids = ['first', 'second', 'photo', 'sent']
    bot.client.call = AsyncMock(side_effect=[*({'message_id': mid} for mid in ids), {'id': '99'}])
    image = msg.Image(url='https://example.org/photo')
    chain = msg.MessageChain([msg.Plain(text='x' * 2001), image, msg.At(target='42'), msg.Plain(text=' hi')])
    assert bot.get_launcher_id(event.to_legacy_event()) == 'chat'
    result = await bot.reply_message(event.to_legacy_event(), chain, quote_origin=True)
    assert result.message_id == 'sent'
    assert result.raw == {'message_ids': ids}
    assert bot.client.call.await_args_list == [
        call('sendMessage', chat_id='chat', text='x' * 2000),
        call('sendMessage', chat_id='chat', text='x'),
        call('sendPhoto', chat_id='chat', photo=image.url),
        call('sendMessage', chat_id='chat', text='@42 hi'),
    ]
    await bot.call_platform_api('get_me')
    bot.client.call.assert_awaited_with('getMe')
    with pytest.raises(NotSupportedError):
        await bot.call_platform_api('setWebhook')
    with pytest.raises(NotSupportedError):
        await bot.send_message('person', '42', msg.MessageChain([msg.Image(path='/tmp/private')]))
    with pytest.raises(NotSupportedError):
        await bot.edit_message('person', '42', 'sent', chain)


@pytest.mark.asyncio
async def test_eba_listener_fallback_order(bot):
    event = await bot.event_converter.target2yiri(update(), '99', '')
    generic, eba = AsyncMock(), AsyncMock()
    bot.register_listener(events.Event, generic)
    bot.register_listener(events.EBAEvent, eba)
    await bot._dispatch_eba_event(event)
    eba.assert_awaited_once_with(event, bot)
    generic.assert_not_awaited()
    bot.unregister_listener(events.EBAEvent, eba)
    await bot._dispatch_eba_event(event)
    generic.assert_awaited_once_with(event, bot)


@pytest.mark.asyncio
@pytest.mark.parametrize('quote_origin', [True, False])
async def test_event_reply_and_recovery_use_original_chat(bot, quote_origin):
    from langbot.pkg.agent.runner.run_recovery import _RecoveryDeliveryAdapter

    bot.client.call = AsyncMock(return_value={'message_id': 'out'})
    chain = msg.MessageChain([msg.Plain(text='reply')])
    target = {'target_type': 'person', 'target_id': 'original-chat', 'message_id': 'msg1'}
    delivery = Mock(reply_target=target)
    delivery.model_dump.return_value = {'reply_target': target}
    event = SimpleNamespace(event_type='message.received', delivery=delivery, data={})
    recovered = _RecoveryDeliveryAdapter(bot, event, quote_origin=quote_origin)
    result = await recovered.reply_message(None, chain, quote_origin=quote_origin)
    assert result.message_id == 'out'
    bot.client.call.assert_awaited_once_with('sendMessage', chat_id='original-chat', text='reply')
    await bot.reply_to_event(context={}, target_type='person', target_id='live-chat', message=chain)
    bot.client.call.assert_awaited_with('sendMessage', chat_id='live-chat', text='reply')


@pytest.mark.asyncio
async def test_poll_timeout_transport_error_redaction_and_shutdown(bot):
    session = bot.client._session = Mock()
    session.close = AsyncMock()
    session.post.side_effect = [TimeoutError(), aiohttp.ClientError('99:secret')]
    with pytest.raises(ZaloError) as timeout:
        await bot.client.call('getUpdates')
    assert timeout.value.code == 408
    with pytest.raises(ZaloError) as exc:
        await bot.client.call('sendMessage', chat_id='a', text='b')
    assert 'secret' not in str(exc.value)
    assert not session.post.call_args.kwargs['allow_redirects']
    bot.client.call = AsyncMock(side_effect=ZaloError('getMe', 503))
    task = asyncio.create_task(bot.run_async())
    await asyncio.sleep(0)
    await bot.kill()
    await asyncio.wait_for(task, timeout=1)
    session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_private_image_url_never_reaches_media_consumers(bot):
    from langbot.pkg.utils.outbound_url import UnsafeOutboundUrlError

    callback = AsyncMock()
    bot.register_listener(events.EBAEvent, callback)
    raw = update(photo_url='http://127.0.0.1/image')
    raw['event_name'] = 'message.image.received'
    with pytest.raises(UnsafeOutboundUrlError):
        await bot._dispatch(raw)
    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_poll_envelope_and_idle_response(bot, monkeypatch):
    from langbot.pkg.utils import httpclient

    session = bot.client._session = Mock()
    response = AsyncMock(status=200)
    session.post.return_value = AsyncMock()
    session.post.return_value.__aenter__.return_value = response
    data = update()
    read = AsyncMock(side_effect=[{'ok': False, 'error_code': 408}, {'ok': True, 'result': data}])
    monkeypatch.setattr(httpclient, 'read_json_limited', read)
    assert await bot.client.call('getUpdates', timeout='30') == {}
    assert await bot.client.call('getUpdates', timeout='30') == data
    assert session.post.call_args.kwargs['json'] == {'timeout': '30'}
    assert session.post.call_args.args[0] == 'https://bot-api.zaloplatforms.com/bot99:secret/getUpdates'


def bind(bot, *, mode='auto', deployment='cloud', prefix='https://example.org/core/'):
    bot.config['connection_mode'] = mode
    bot.bind_runtime(
        SimpleNamespace(
            bot_entity=SimpleNamespace(uuid='bot-1'),
            ap=SimpleNamespace(
                deployment=SimpleNamespace(mode=deployment),
                instance_config=SimpleNamespace(data={'api': {'webhook_prefix': prefix}}),
            ),
        )
    )


@pytest.mark.asyncio
async def test_cloud_webhook_dispatch_and_shutdown(bot):
    import quart

    app = quart.Quart(__name__)
    bind(bot)
    bot.client.call = AsyncMock(side_effect=[{'id': '99'}, {}, {}])
    received = asyncio.Event()
    listener = AsyncMock(side_effect=lambda *_: received.set())
    bot.register_listener(events.EBAEvent, listener)
    task = asyncio.create_task(bot.run_async())
    try:
        await asyncio.sleep(0)
        assert [c.args[0] for c in bot.client.call.await_args_list] == ['getMe', 'getWebhookInfo', 'setWebhook']
        kwargs = bot.client.call.await_args.kwargs
        assert kwargs['url'] == 'https://example.org/core/bots/bot-1'
        headers = {'X-Bot-Api-Secret-Token': kwargs['secret_token']}

        async def send(*, bot_id='bot-1', path='', **options):
            async with app.test_request_context('/', method='POST', **options):
                response = await bot.handle_unified_webhook(bot_id, path, quart.request)
                return response.status_code

        assert await send(json=update()) == 401
        assert await send(json=update(), headers={'X-Bot-Api-Secret-Token': 'wrong'}) == 401
        assert await send(json=update(), headers=headers, bot_id='different') == 404
        assert await send(json=update(), headers=headers, path='other') == 404
        assert await send(data=b'bad', headers=headers) == 415
        assert await send(json={'a': 'x' * 1048576}, headers=headers) == 413
        assert await send(json={'event_name': 'message.text.received'}, headers=headers) == 400
        assert await send(json={'ok': True, 'result': update()}, headers=headers) == 200
        await asyncio.wait_for(received.wait(), timeout=2)
        assert await send(json=update(), headers=headers) == 200
        await asyncio.sleep(0)
        listener.assert_awaited_once()
        assert listener.await_args.args[0].chat_id == 'chat'
    finally:
        await bot.kill()
        await asyncio.wait_for(task, timeout=2)
    assert await send(json=update(), headers=headers) == 503
    assert bot.client.call.await_count == 3


@pytest.mark.asyncio
async def test_webhook_ownership_and_auto_defaults(bot):
    from langbot.pkg.platform.adapters.zalo.webhook import callback_url

    bind(bot, deployment='local')
    assert not bot._webhook.enabled
    bind(bot, prefix='http://127.0.0.1:5300')
    assert not bot._webhook.enabled
    assert (
        callback_url({'webhook_prefix': 'http://localhost', 'extra_webhook_prefix': 'https://bot.example'}, 'b')
        == 'https://bot.example/bots/b'
    )
    with pytest.raises(ValueError, match='HTTPS'):
        bind(bot, mode='webhook', prefix='http://localhost')
    bind(bot, mode='webhook', deployment='local')
    assert bot._webhook.enabled
    bot.client.call = AsyncMock(return_value={'url': 'https://other.example/bots/other'})
    with pytest.raises(ValueError, match='conflict'):
        await bot._webhook.configure(bot.client)
    bot.client.call.assert_awaited_once_with('getWebhookInfo')
    bind(bot, mode='polling')
    bot.client.call = AsyncMock(return_value={'url': 'https://example.org/core/bots/bot-1'})
    await bot._webhook.configure(bot.client)
    assert bot.client.call.await_args_list == [call('getWebhookInfo'), call('deleteWebhook')]


@pytest.mark.asyncio
@pytest.mark.parametrize('group', [False, True])
async def test_zalo_and_telegram_share_text_event_and_reply_contract(bot, group):
    import telegram

    from langbot.pkg.platform.adapters.telegram.adapter import TelegramAdapter

    chat_id = -123 if group else 123
    tg_send = AsyncMock(return_value=SimpleNamespace(message_id=901))
    tg = TelegramAdapter.model_construct(bot=SimpleNamespace(send_message=tg_send), config={}, listeners={})
    message = {
        'date': 1724000000,
        'message_id': 10,
        'from': {'id': 456, 'is_bot': False, 'first_name': 'Mai'},
        'chat': {'id': chat_id, 'type': 'group' if group else 'private'},
        'text': 'hello',
    }
    telegram_update = telegram.Update.de_json({'update_id': 1, 'message': message}, None)
    zalo_update = update(group, text='hello', message_id='10', **{'from': {'id': '456', 'display_name': 'Mai'}})
    zalo_update['message']['chat']['id'] = str(chat_id)
    tg_event = await tg.event_converter.target2yiri(telegram_update, tg.bot, '99')
    zalo_event = await bot.event_converter.target2yiri(zalo_update, '99', '')
    bot.client.call = AsyncMock(return_value={'message_id': '901'})
    for adapter, event, send in ((tg, tg_event, tg_send), (bot, zalo_event, bot.client.call)):
        assert isinstance(event, events.MessageReceivedEvent)
        assert event.type == 'message.received' and event.type in adapter.get_supported_events()
        assert str(event.chat_id) == str(chat_id) and str(event.sender.id) == '456'
        assert event.chat_type == tg_event.chat_type and event.timestamp == tg_event.timestamp
        assert [part.text for part in event.message_chain if isinstance(part, msg.Plain)] == ['hello']
        received = AsyncMock()
        adapter.register_listener(events.EBAEvent, received)
        await adapter._dispatch_eba_event(event)
        received.assert_awaited_once_with(event, adapter)
        result = await adapter.reply_message(event, msg.MessageChain([msg.Plain(text='answer')]))
        assert str(send.await_args.kwargs['chat_id']) == str(chat_id)
        assert send.await_args.kwargs['text'] == 'answer'
        assert isinstance(result, events.MessageResult)
        assert str(result.message_id) == '901' and result.raw == {'message_ids': [result.message_id]}
