import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import events, message as msg
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from langbot.pkg.platform.adapters.qwpad import QWPadAdapter, adapter
from langbot.pkg.platform.adapters.qwpad.client import QWPadAuthError, QWPadClient, QWPadError
from langbot.pkg.platform.adapters.qwpad.event_converter import received
from langbot.pkg.platform.adapters.qwpad import media
from langbot.pkg.platform.adapters.qwpad.message_converter import TEXT_LIMIT, outgoing
from langbot.pkg.utils import httpclient

ME = '16888511111111111'
USER = '78813000000000019'
ROOM = '10888888888888888'
MID = '1382170000000000000'


def sample(eid=9, room='0', sender=USER, at=False, when=1_792_627_702):
    data = {'content': 'hello'}
    if at:
        data['atList'] = [{'userId': ME, 'nickname': 'Employee'}]
    return {
        'id': eid,
        'type': 15000,
        'display': {'category': 'chat', 'roomName': 'Team'},
        'message': {
            'msgType': 0,
            'structured': {
                'senderId': sender,
                'receiverId': ME,
                'senderName': 'Colleague',
                'timestamp': when,
                'fromRoomId': room,
                'msgUniqueIdentifier': MID,
                'msgData': data,
            },
        },
    }


def bot():
    return QWPadAdapter({'access_token': 'wxa_synthetic'}, AsyncMock(spec=AbstractEventLogger))


def media_event(kind, payload, **structured):
    item = sample()
    item['message']['msgType'] = kind
    item['message']['structured'].update(msgData=payload, **structured)
    return item


async def test_image_only_event_reaches_agent_with_media(monkeypatch):
    instance = bot()
    instance.bot_account_id = ME
    listener = AsyncMock()
    instance.register_listener(events.MessageReceivedEvent, listener)
    instance._client.request = AsyncMock(return_value={'cloudUrl': 'https://storage.example.test/object'})
    download = AsyncMock(return_value=b'\x89PNG\r\n\x1a\nfixture')
    monkeypatch.setattr(media, 'download_storage', download)
    item = media_event(14, {'fileId': 'test-id', 'fileAesKey': 'test-key', 'fileSize': '32', 'imageHasHd': 0})

    await instance._handle_page([item], 9, 0)

    instance._client.request.assert_awaited_once_with(
        '/cloud/wxWorkDownload',
        body={'fileId': 'test-id', 'fileAeskey': 'test-key', 'fileSize': 32, 'fileType': 2},
        timeout=7,
    )
    download.assert_awaited_once_with('https://storage.example.test/object')
    event = listener.await_args.args[0]
    image = next(component for component in event.message_chain.root if isinstance(component, msg.Image))
    assert image.base64.startswith('data:image/png;base64,')
    assert not event.source_platform_object.get('fileAesKey')


async def test_wechat_image_retries_available_thumbnail(monkeypatch):
    client = QWPadClient('wxa_synthetic')
    client.request = AsyncMock(
        side_effect=[QWPadError('upstream failed'), {'cloudUrl': 'https://storage.example.test/img'}]
    )
    monkeypatch.setattr(media, 'download_storage', AsyncMock(return_value=b'\xff\xd8\xfffixture'))
    item = media_event(
        101,
        {
            'fileBigHttpUrl': 'https://imunion.weixin.qq.com/big',
            'fileThumbHttpUrl': 'https://imunion.weixin.qq.com/small',
            'fileAuthKey': 'access',
            'fileAesKey': 'aes',
            'fileBigSize': 200,
            'fileThumbSize': 20,
        },
    )
    assert isinstance(await media.receive_media(client, item), msg.Image)
    assert [(c.args[0], c.kwargs['body']['fileType']) for c in client.request.await_args_list] == [
        ('/cloud/wxDownload', 1),
        ('/cloud/wxDownload', 3),
    ]


async def test_voice_transcript_uses_original_server_id():
    client = QWPadClient('wxa_synthetic')
    client.request = AsyncMock(side_effect=[{'voiceId': 'test-voice'}, {'isEnd': True, 'text': '语音内容'}])
    original_id = '17353694689710555423'
    component = await media.receive_media(client, media_event(16, {}, msgServerId=original_id, seq=8))
    assert isinstance(component, msg.Plain) and component.text == '语音内容'
    assert [c.kwargs['body'] for c in client.request.await_args_list] == [
        {'msgServerId': int(original_id)},
        {'msgServerId': int(original_id), 'voiceId': 'test-voice', 'seq': 8},
    ]


async def test_voice_falls_back_to_audio_and_failed_media_is_still_dispatched(monkeypatch):
    instance = bot()
    instance.bot_account_id = ME
    listener = AsyncMock()
    instance.register_listener(events.MessageReceivedEvent, listener)
    instance._client.request = AsyncMock(
        side_effect=[QWPadError('transcription failed'), {'cloudUrl': 'https://storage.example.test/voice'}]
    )
    monkeypatch.setattr(media, 'download_storage', AsyncMock(return_value=b'\x02#!SILK_V3fixture'))
    item = media_event(9, {'fileInfo': {'fileId': 'id', 'aesKey': 'key', 'voiceTime': 2}}, msgServerId='77')
    await instance._handle_page([item], 9, 0)
    voice = next(part for part in listener.await_args.args[0].message_chain.root if isinstance(part, msg.Voice))
    assert voice.length == 2 and voice.base64
    assert instance._client.request.await_args.kwargs['body']['fileType'] == 5

    item = media_event(1, {})
    item['id'] = 10
    item['message']['structured']['msgUniqueIdentifier'] = 'other-message'
    await instance._handle_page([item], 10, 0)
    assert any(
        isinstance(part, msg.Plain) and '图片暂无法读取' in part.text
        for part in listener.await_args.args[0].message_chain.root
    )


def test_discovery_and_manifest():
    from langbot.pkg.discover.engine import ComponentDiscoveryEngine

    instance = bot()
    manifest = yaml.safe_load(Path(adapter.__file__).with_name('manifest.yaml').read_text())
    assert manifest['spec']['supported_events'] == instance.get_supported_events()
    assert manifest['spec']['supported_apis']['required'] == instance.get_supported_apis()
    assert manifest['metadata']['name'] == 'qwpad'
    assert 'wxa_synthetic' not in repr(instance) and 'config' not in instance.model_dump()
    candidates = ComponentDiscoveryEngine(None).load_component_manifests_in_dir('pkg/platform/adapters', max_depth=3)
    selection = next(component for component in candidates if component.metadata.name == 'qwpad')
    assert selection.get_python_component_class() is QWPadAdapter


@pytest.mark.parametrize('type_number', [None, 2001, 2005, 38, 2180])
def test_read_receipts_and_service_cards_never_trigger(type_number):
    item = sample()
    item['message']['msgType'] = type_number
    assert received(item, ME) is None


def test_inbound_ids_self_filter_and_mention():
    event, anchor = received(sample(), ME)
    assert str(event.chat_id) == USER and event.message_id == MID
    assert event.to_legacy_event().sender.id == USER
    assert anchor['msgData'] == {'content': 'hello'} and anchor['type'] == 0
    event, _ = received(sample(room=ROOM, at=True), ME)
    assert event.group.id == ROOM and event.group.name == 'Team'
    assert [part.target for part in event.message_chain.root if isinstance(part, msg.At)] == [ME]


def test_inbound_uses_display_nickname_when_native_name_is_an_id():
    item = sample()
    item['message']['structured']['senderName'] = USER
    item['display']['senderName'] = '企微昵称'
    event, anchor = received(item, ME)
    assert event.sender.nickname == '企微昵称'
    assert anchor['showName'] == '企微昵称'


async def test_missing_sender_names_are_resolved_in_one_batch_and_reused():
    instance = bot()
    instance.bot_account_id = ME
    second_user = '78813000000000029'
    instance._client.contact_names = AsyncMock(return_value={USER: '企业客户', second_user: '企微同事'})
    listener = AsyncMock()
    instance.register_listener(events.MessageReceivedEvent, listener)
    first = sample(eid=9)
    second = sample(eid=10, sender=second_user, room=ROOM)
    for item in (first, second):
        del item['message']['structured']['senderName']
    await instance._handle_page([first, second], 10, 0)
    instance._client.contact_names.assert_awaited_once_with([USER, second_user])
    assert [call.args[0].sender.nickname for call in listener.await_args_list] == ['企业客户', '企微同事']
    assert instance._seen[(USER, MID, USER)]['showName'] == '企业客户'
    assert await instance.contact_names([USER]) == {USER: '企业客户'}
    assert instance._client.contact_names.await_count == 1


async def test_missing_sender_name_does_not_block_messages_when_contacts_fail():
    instance = bot()
    instance.bot_account_id = ME
    instance._client.contact_names = AsyncMock(side_effect=QWPadError('Contact lookup unavailable'))
    listener = AsyncMock()
    instance.register_listener(events.MessageReceivedEvent, listener)
    item = sample()
    del item['message']['structured']['senderName']
    await instance._handle_page([item], 9, 0)
    assert listener.await_args.args[0].sender.nickname == USER
    assert instance._cursor == 9


async def test_contact_lookup_only_accepts_matching_ids_and_prefers_nickname():
    client = QWPadClient('wxa_synthetic')
    client.request = AsyncMock(
        return_value={
            'contactList': [
                {'userId': ROOM, 'nickname': 'Another contact'},
                {'userId': USER, 'realName': 'Different name', 'nickname': '企业昵称'},
            ]
        }
    )
    assert await client.contact_names([USER]) == {USER: '企业昵称'}
    client.request.assert_awaited_once_with('/contact/batchGetUserinfo', body={'userIdList': [USER]}, timeout=3)
    ignored = sample(sender=ME)
    assert received(ignored, ME) is None
    ignored = sample()
    ignored['display']['category'] = 'system'
    assert received(ignored, ME) is None
    ignored = sample()
    ignored['message']['structured']['receiverId'] = '987'
    assert received(ignored, ME) is None


def test_outgoing_splits_without_loss_and_validates_before_writes():
    plain = msg.Plain(text='A' * (TEXT_LIMIT + 10))
    packets = outgoing(ROOM, True, msg.MessageChain([msg.At(target=USER), plain]), None)
    assert [path for path, _ in packets] == ['/msg/sendHyperText', '/msg/sendText']
    assert packets[0][1]['content'][0] == {'subtype': 1, 'text': USER}
    assert packets[0][1]['content'][1]['text'] + packets[1][1]['content'] == plain.text
    with pytest.raises(NotSupportedError):
        outgoing(USER, False, msg.MessageChain([msg.At(target=USER)]), None)


async def test_dispatch_quote_guard_and_rejected_send():
    instance = bot()
    instance.bot_account_id = ME
    exact, generic = AsyncMock(), AsyncMock()
    instance.register_listener(events.MessageReceivedEvent, exact)
    instance.register_listener(events.EBAEvent, generic)
    req = AsyncMock(return_value={'isSendSuccess': 1, 'msgUniqueIdentifier': MID})
    instance._client.request = req
    await instance._handle_page([sample(eid=5, when=100), sample(eid=9), sample(eid=10)], 10, 1_790_000_000)
    exact.assert_awaited_once()
    generic.assert_not_awaited()
    source = exact.await_args.args[0]
    chain = msg.MessageChain([msg.Plain(text='reply')])
    result = await instance.reply_message(source, chain, quote_origin=True)
    assert result.message_id == MID
    path = req.await_args.args[0]
    body = req.await_args.kwargs['body']
    assert path == '/msg/sendHyperText' and body['toId'] == USER and body['reply']['msgUniqueIdentifier'] == MID
    assert body['content'] == [{'subtype': 0, 'text': ''}, {'subtype': 0, 'text': 'reply'}]
    with pytest.raises(ValueError):
        await instance.reply_message(source.model_copy(update={'chat_id': ROOM}), chain, quote_origin=True)
    req.return_value = {'isSendSuccess': 0}
    with pytest.raises(QWPadError, match='acknowledge'):
        await instance.send_message('person', USER, chain)
    assert req.await_count == 2


async def test_poll_resume_and_shutdown():
    instance = bot()
    entered = asyncio.Event()
    ready = asyncio.Event()

    async def poll(cursor):
        if cursor == 0:
            return [sample(when=int(time.time()))], 9
        assert cursor == 9
        entered.set()
        await ready.wait()

    instance._client.account = AsyncMock(return_value=ME)
    instance._client.events = AsyncMock(side_effect=poll)
    listener = AsyncMock()
    instance.register_listener(events.MessageReceivedEvent, listener)
    runner = asyncio.create_task(instance.run_async())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert instance.bot_account_id == ME
        listener.assert_awaited_once()
    finally:
        assert await instance.kill()
        await asyncio.gather(runner, return_exceptions=True)
    assert runner.cancelled()


async def test_http_contract_and_redaction(monkeypatch):
    calls = []
    responses = [
        (200, {'code': 0, 'data': {'errorCode': 0, 'userOnlineStatus': 0, 'userId': ME}}),
        (200, {'code': 0, 'data': {'errorCode': 0, 'userOnlineStatus': 2, 'userId': ME}}),
        (200, {'code': 0, 'data': {'items': [sample()], 'nextId': 9}}),
        (200, {'code': 401400, 'msg': 'wxa_synthetic', 'data': {}}),
    ]

    class Result:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    class Session:
        def request(self, method, url, **kwargs):
            calls.append((method, url, kwargs))
            result = Result()
            result.status, result.data = responses.pop(0)
            return result

    async def read(response):
        return response.data

    monkeypatch.setattr(httpclient, 'get_session', Session)
    monkeypatch.setattr(httpclient, 'read_json_limited', read)
    client = QWPadClient('wxa_synthetic')
    assert await client.account() == ''
    assert await client.account() == ME
    assert (await client.events(3))[1] == 9
    with pytest.raises(QWPadAuthError) as exc:
        await client.events(9)
    assert 'wxa_synthetic' not in str(exc.value)
    assert calls[0][0:2] == ('POST', 'https://api.qwpad.com/user/getLoginStatus')
    assert calls[2][0:2] == ('GET', 'https://api.qwpad.com/events')
    assert calls[2][2]['params'] == {'afterId': 3, 'format': 'unified', 'waitSeconds': 25, 'limit': 100, 'type': 15000}
    assert all(
        item[2]['headers']['Authorization'] == 'Bearer wxa_synthetic' and not item[2]['allow_redirects']
        for item in calls
    )
