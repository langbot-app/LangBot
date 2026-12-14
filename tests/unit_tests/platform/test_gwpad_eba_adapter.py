import asyncio
import base64
import json
import ssl
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call

import pytest
import yaml
from aiohttp import ClientSession, TCPConnector, web
from aiohttp.test_utils import TestServer
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import entities, events, message as msg
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from langbot.pkg.platform.adapters.gwpad import GWPadAdapter, adapter
from langbot.pkg.platform.adapters.gwpad.client import GWPadClient, GWPadError
from langbot.pkg.platform.adapters.gwpad.event_converter import received
from langbot.pkg.platform.adapters.gwpad.message_converter import outgoing
from langbot.pkg.utils import httpclient

MID = '90071992547409935'
ROOM = 'test@chatroom'


def bot(**kwargs):
    instance = GWPadAdapter(
        {'mode': 'cloud', 'access_token': 'test-only', **kwargs}, AsyncMock(spec=AbstractEventLogger)
    )
    instance.bot_account_id = 'me'
    return instance


def sample(chat=ROOM, **fields):
    return {
        'direction': 'incoming',
        'type': 1,
        'new_msg_id': MID,
        'conversation_id': chat,
        'sender_id': 'user',
        'recipient_id': 'me',
        'is_group': chat == ROOM,
        'content': ' test\n中文 ',
        'created_at': 1700000000,
        'reply_context': {
            'to_wxid': chat,
            'chat_user_id': chat,
            'from_user_id': 'user',
            'svr_id': MID,
            'new_msg_id': MID,
            'msg_type': 1,
        },
        **fields,
    }


def result(data):
    return {'Code': 0, 'Success': True, 'Data': data}


def frame(*items):
    return json.dumps(
        result(
            {
                'type': 'sync_message',
                'data': {
                    'schema': 'wechatpad.message.v2',
                    'count': len(items),
                    'messages': items,
                },
            }
        )
    )


def test_discovery_with_legacy_adapter():
    from langbot.pkg.discover.engine import ComponentDiscoveryEngine

    engine = ComponentDiscoveryEngine(None)
    current = engine.load_component_manifests_in_dir('pkg/platform/adapters', max_depth=3)
    legacy = engine.load_component_manifest('pkg/platform/sources/wechatpad.yaml')
    assert legacy.metadata.name == 'wechatpad'
    matches = [entry for entry in current if entry.metadata.name == 'gwpad']
    assert len(matches) == 1 and matches[0].get_python_component_class() is GWPadAdapter


def test_manifest():
    folder = Path(adapter.__file__).parent
    manifest = yaml.safe_load((folder / 'manifest.yaml').read_text(encoding='utf-8'))
    spec = manifest['spec']
    instance = bot()
    assert manifest['metadata']['name'] == 'gwpad'
    assert (folder / manifest['metadata']['icon']).is_file()
    assert getattr(adapter, manifest['execution']['python']['attr']) is GWPadAdapter
    mode = next(field for field in spec['config'] if field['name'] == 'mode')
    assert mode['type'] == 'select' and mode['default'] == 'local'
    # LangBot's dynamic form filters out choices without a non-empty name.
    assert [option.get('name') for option in mode['options']] == ['local', 'cloud']
    assert spec['supported_events'] == instance.get_supported_events()
    assert spec['supported_apis']['required'] + spec['supported_apis']['optional'] == instance.get_supported_apis()
    assert [row['action'] for row in spec['platform_specific_apis']] == ['send_video', 'send_location', 'send_gif']
    assert 'test-only' not in repr(instance) and 'access_token' not in instance.model_dump()


@pytest.mark.parametrize(
    'overrides',
    [
        {'mode': 'other'},
        {'mode': 'local'},
        {'access_token': ''},
        {'api_url': 'http://example.org'},
        {'websocket_url': 'ws://example.org'},
        {'api_url': 'https://example.org/api'},
        {'api_url': 'https://user:pass@example.org/v1'},
        {'websocket_url': 'wss://example.org/ws/sync?key=x'},
    ],
)
def test_reject_invalid_config(overrides):
    with pytest.raises(ValueError):
        bot(**overrides)


async def test_cloud_routes_and_failure_redaction(monkeypatch):
    client = bot()._client
    session = MagicMock()
    monkeypatch.setattr(httpclient, 'get_session', lambda: session)
    response = session.request.return_value.__aenter__.return_value
    response.status = 200
    monkeypatch.setattr(
        httpclient,
        'read_json_limited',
        AsyncMock(
            side_effect=[
                result({'ticket': 'one+use'}),
                {'Code': -8, 'Success': False, 'Message': 'test-only'},
            ]
        ),
    )
    session.ws_connect = AsyncMock()
    await client.connect()
    assert session.request.call_args.args == ('POST', 'https://api.gwpad.com/v1/Runtime/WebSocketTicket')
    assert session.request.call_args.kwargs['headers'] == {'X-Cloud-Access-Token': 'test-only'}
    assert session.request.call_args.kwargs['allow_redirects'] is False
    assert session.ws_connect.call_args.args == ('wss://api.gwpad.com/ws/sync',)
    assert session.ws_connect.call_args.kwargs['params'] == {'ticket': 'one+use'}
    assert 'headers' not in session.ws_connect.call_args.kwargs
    with pytest.raises(GWPadError, match='Code -8') as err:
        await client.request('/Msg/SendTxt', {})
    assert 'test-only' not in str(err.value)
    assert session.request.call_count == 2


def tls_contexts(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'localhost')])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address('127.0.0.1'))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = tmp_path / 'certificate.pem', tmp_path / 'key.pem'
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert_file, key_file)
    return server, ssl.create_default_context(cafile=str(cert_file))


@pytest.mark.parametrize('mode', ['local', 'cloud'])
async def test_login_ticket_reconnect_reply_and_shutdown(mode, tmp_path, monkeypatch):
    cloud = mode == 'cloud'
    prefix = '/v1' if cloud else '/api'
    token_header = 'X-Cloud-Access-Token' if cloud else 'X-Access-Token'
    server_ssl, client_ssl = tls_contexts(tmp_path) if cloud else (None, True)
    app = web.Application()
    tickets, sent = [], []
    done = asyncio.Event()

    async def route(request):
        if request.path == '/ws/sync':
            assert 'X-Access-Token' not in request.headers and 'X-Cloud-Access-Token' not in request.headers
            assert dict(request.query) == {'ticket': tickets[-1]}
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json(result({'type': 'connection_ready'}))
            await ws.send_str(frame(sample(message_context={'mentioned_user_ids': ['me']})))
            if len(tickets) == 1:
                await ws.close()
            else:
                await ws.send_str(frame(sample('user')))
                await ws.receive()
            return ws
        assert request.headers[token_header] == 'test-only'
        assert ('X-Access-Token' if cloud else 'X-Cloud-Access-Token') not in request.headers
        if request.path == prefix + '/Login/GetLoginStatus':
            assert request.method == 'GET' and request.query['autoLogin'] == 'false'
            return web.json_response(result({'online': True, 'wxid': 'me'}))
        assert request.method == 'POST'
        if request.path == prefix + '/Runtime/WebSocketTicket':
            tickets.append(f'ticket-{len(tickets)}')
            return web.json_response(result({'ticket': tickets[-1]}))
        if request.path == prefix + '/Group/GetChatRoomMemberDetail':
            assert await request.json() == {'QID': ROOM}
            return web.json_response(
                result({'NewChatroomData': {'ChatRoomMember': [{'UserName': 'user', 'NickName': '昵称'}]}})
            )
        assert request.path == prefix + '/Msg/SendTxt'
        sent.append(await request.json())
        return web.json_response(result({'List': [{'NewMsgId': int(MID)}]}))

    app.router.add_route('*', '/{any:.*}', route)
    server = TestServer(app)
    await server.start_server(ssl=server_ssl)
    async with server, ClientSession(connector=TCPConnector(ssl=client_ssl)) as session:
        monkeypatch.setattr(httpclient, 'get_session', lambda: session)
        origin = str(server.make_url('/')).rstrip('/')
        instance = bot(
            mode=mode, api_url=origin + prefix + '/', websocket_url='' if cloud else origin.replace('http:', 'ws:')
        )
        instance.bot_account_id = ''

        async def listener(event, owner):
            reply_chain = msg.MessageChain([msg.Plain(text='ok')])
            if event.chat_id == ROOM:
                assert event.message_chain.root[1].target == owner.bot_account_id
                reply_chain.insert(0, msg.At(target=event.sender.id))
            reply = await owner.reply_message(event.to_legacy_event(), reply_chain, quote_origin=event.chat_id == ROOM)
            assert reply.message_id == MID
            if event.chat_id == 'user':
                done.set()

        instance.register_listener(events.EBAEvent, listener)
        task = asyncio.create_task(instance.run_async())
        try:
            await asyncio.wait_for(done.wait(), 6)
            assert instance.bot_account_id == 'me'
            assert tickets == ['ticket-0', 'ticket-1']
            assert [body['ToWxid'] for body in sent] == [ROOM, 'user']
            assert sent[0] == {'ToWxid': ROOM, 'At': 'user', 'Content': '@昵称 ok', 'Type': 1}
            assert not sent[1].get('At')
        finally:
            await instance.kill()
        assert task.done()


async def test_dispatch_and_echo_filter():
    instance = bot()
    specific, generic, legacy = AsyncMock(), AsyncMock(), AsyncMock()
    instance.register_listener(events.EBAEvent, generic)
    instance.register_listener(events.MessageReceivedEvent, specific)
    instance.register_listener(events.GroupMessage, legacy)
    item = sample(message_context={'mentioned_user_ids': ['me', 'notify@all']})
    await instance._handle_frame('invalid')
    await instance._handle_frame(
        frame(
            None,
            sample(direction='outgoing'),
            sample(sender_id='me'),
            sample(recipient_id='other'),
            sample(type=51),
            sample(created_at=None),
            item,
            item,
        )
    )
    specific.assert_awaited_once()
    generic.assert_not_called()
    event = specific.await_args.args[0]
    assert event.sender.id == 'user' and event.group.id == ROOM and event.chat_type == entities.ChatType.GROUP
    source, mention, everyone, text = event.message_chain.root
    assert source.id == MID and source.time.timestamp() == item['created_at']
    assert mention.target == 'me' and isinstance(everyone, msg.AtAll)
    assert text.text == item['content']
    instance.unregister_listener(events.MessageReceivedEvent, specific)
    instance.unregister_listener(events.EBAEvent, generic)
    await instance._dispatch(event)
    assert isinstance(legacy.await_args.args[0], events.GroupMessage)
    friend = AsyncMock()
    instance.register_listener(events.FriendMessage, friend)
    await instance._handle_frame(frame(sample('user')))
    assert friend.await_args.args[0].sender.id == 'user'


@pytest.mark.parametrize('chat', [ROOM, 'user'])
async def test_quote_context_and_media(chat):
    instance = bot()
    instance._client.request = AsyncMock(return_value={'new_msg_id': MID})
    item = sample(chat, type=49, app={'reference': {'svr_id': '42', 'content': 'origin', 'from_user_id': 'other'}})
    event = await received(instance._client, item, MID)
    quote = event.message_chain.root[1]
    assert quote.id == '42' and quote.origin.root[0].text == 'origin'
    await instance.reply_message(event, msg.MessageChain([msg.Plain(text='reply')]), quote_origin=True)
    instance._client.request.assert_awaited_once_with(
        '/Msg/Quote', {'content': 'reply', 'reply_context': item['reply_context']}
    )
    await instance.reply_message(event.to_legacy_event(), msg.MessageChain([msg.Image(base64='YQ==')]), True)
    assert instance._client.request.await_args == call(
        '/Msg/UploadImg',
        {
            'ToWxid': chat,
            'Base64': 'YQ==',
            'reply_context': item['reply_context'],
        },
    )
    assert instance._client.request.await_count == 2


@pytest.mark.parametrize(
    'change',
    [
        {'chat_user_id': 'other'},
        {'to_wxid': 'other'},
        {'from_user_id': 'other'},
        {'svr_id': '123'},
        {'svr_id': ''},
    ],
)
async def test_reject_mismatched_quote_before_send(change):
    instance = bot()
    instance._client.request = AsyncMock()
    item = sample()
    item['reply_context'].update(change)
    event = await received(instance._client, item, MID)
    with pytest.raises(ValueError):
        await instance.reply_message(event, msg.MessageChain([msg.Plain(text='x')]), True)
    instance._client.request.assert_not_called()


async def test_mixed_send_order():
    instance = bot()
    instance._client.request = AsyncMock(return_value={'newMsgId': MID})
    chain = msg.MessageChain(
        [
            msg.At(target='user', display='Test'),
            msg.Plain(text='hello'),
            msg.Image(base64='data:image/png;base64,YQ=='),
            msg.AtAll(),
            msg.File(name='example.txt', base64='YQ=='),
            msg.Voice(length=2, base64=base64.b64encode(b'#!SILK_V3data').decode()),
            msg.WeChatEmoji(emoji_md5='0' * 32, emoji_size=2),
            msg.WeChatLink(link_title='Link', link_url='https://example.org'),
        ]
    )
    reply = await instance.send_message('group', ROOM, chain)
    assert reply.message_id == MID
    calls = instance._client.request.await_args_list
    assert [c.args[0] for c in calls] == [
        '/Msg/SendTxt',
        '/Msg/UploadImg',
        '/Msg/SendTxt',
        '/Msg/SendFile',
        '/Msg/SendVoice',
        '/Msg/SendEmoji',
        '/Msg/SendAppMessage',
    ]
    assert calls[0].args[1] == {'ToWxid': ROOM, 'Type': 1, 'Content': '@Test hello', 'At': 'user'}
    assert calls[1].args[1] == {'ToWxid': ROOM, 'Base64': 'YQ=='}
    assert calls[2].args[1]['At'] == 'notify@all'
    assert calls[3].args[1]['FileName'] == 'example.txt'
    assert calls[4].args[1]['VoiceTime'] == 2000 and calls[4].args[1]['Type'] == 4
    assert calls[5].args[1]['TotalLen'] == 2
    assert calls[6].args[1]['items'][0]['link']['title'] == 'Link'


async def test_media_and_untrusted_endpoint():
    client = GWPadClient({'mode': 'cloud', 'access_token': 'test-only'})
    client.request = AsyncMock(side_effect=[b'a', b'b', {'Image': 'Yw=='}])
    ctx = {'endpoint': 'https://example.invalid/ignore', 'msg_id': 4}
    for item, expected in [
        (sample(type=34, voice={'duration_ms': 1340, 'download_context': ctx}), msg.Voice),
        (sample(type=49, file={'name': 'a.txt', 'download_context': ctx}), msg.File),
        (
            sample(
                type=3, image={'cdn_download_contexts': [dict(ctx, variant='standard', file_no='a', file_aes_key='b')]}
            ),
            msg.Image,
        ),
        (sample(type=47, emoji={'md5': '0' * 32, 'length': 8}), msg.WeChatEmoji),
        (sample(type=49, app={'category': 'link', 'url': 'https://example.org'}), msg.WeChatLink),
        (sample(type=43), msg.Unknown),
        (sample(type=3), msg.Unknown),
    ]:
        event = await received(client, item, MID)
        assert isinstance(event.message_chain.root[-1], expected)
        assert 'endpoint' not in str(event.source_platform_object)
    assert client.request.await_args_list == [
        call('/Tools/DownloadVoiceBinary', {'msg_id': 4}, binary=True),
        call('/Tools/DownloadFileBinary', {'msg_id': 4}, binary=True),
        call('/Tools/CdnDownloadImage', {'file_no': 'a', 'file_aes_key': 'b'}),
    ]


async def test_image_chunk_offsets():
    client = bot()._client
    client.request = AsyncMock(side_effect=[{'data': {'buffer': 'YQ=='}}, {'startPos': 1, 'data': {'buffer': 'Yg=='}}])
    assert await client.image({'download_context': {'msg_id': 1, 'to_wxid': ROOM, 'data_len': 2}}, ROOM) == 'YWI='
    assert client.request.await_args.args[1]['section'] == {'start_pos': 1, 'data_len': 1}


async def test_unsupported_chain_fails_before_partial_delivery():
    instance = bot()
    instance._client.request = AsyncMock()
    for unsupported in (msg.Unknown(text='?'), msg.Forward(node_list=[])):
        with pytest.raises(NotSupportedError):
            await instance.send_message('person', 'user', msg.MessageChain([msg.Plain(text='hello'), unsupported]))
    with pytest.raises(ValueError):
        await outgoing('user', msg.MessageChain([msg.Image(url='http://127.0.0.1/private')]), None)
    instance._client.request.assert_not_called()


async def test_account_isolation_and_missing_context():
    first, second = bot(), bot()
    second.bot_account_id = 'other'
    event = await received(first._client, sample(), MID)
    reply = msg.MessageChain([msg.Plain(text='reply')])
    second._client.request = AsyncMock()
    with pytest.raises(ValueError, match='account mismatch'):
        await second.reply_message(event, reply, True)
    second._client.request.assert_not_called()
    first._client.request = AsyncMock()
    event.source_platform_object['reply_context'] = None
    with pytest.raises(ValueError, match='Missing GWPad reply context'):
        await first.reply_message(event, reply, True)
    first._client.request.assert_not_called()
    first._client.request.return_value = {'new_msg_id': MID}
    await first.reply_message(event, reply, False)
    assert first._client.request.await_args.args[0] == '/Msg/SendTxt'


def test_preserve_known_errors_only():
    from langbot.pkg.platform.adapters.gwpad.client import unpack

    with pytest.raises(GWPadError, match='MESSAGE_REFERENCE_SOURCE_MISSING') as err:
        unpack({'Code': -8, 'Success': False, 'CodeValue': 'MESSAGE_REFERENCE_SOURCE_MISSING', 'Message': 'test-only'})
    assert 'test-only' not in str(err.value)


@pytest.mark.parametrize(
    ('http_status', 'reason'),
    [
        (401, 'INVALID_CREDENTIAL'),
        (403, 'WECHAT_ACCOUNT_RESTRICTED'),
        (200, 'CREDENTIAL_EXPIRED'),
        (409, 'ACCESS_TOKEN_ACCOUNT_CONFLICT'),
    ],
)
async def test_rejected_login_stops_adapter_without_reconnecting(monkeypatch, http_status, reason):
    from langbot.pkg.platform.adapters.gwpad.client import GWPadLoginBlocked

    instance = bot()
    http = MagicMock()
    http.request.return_value.__aenter__.return_value.status = http_status
    monkeypatch.setattr(httpclient, 'get_session', lambda: http)
    monkeypatch.setattr(
        httpclient,
        'read_json_limited',
        AsyncMock(return_value={'Success': False, 'CodeValue': reason, 'Message': 'hidden-value'}),
    )
    with pytest.raises(GWPadLoginBlocked) as error:
        await asyncio.wait_for(instance.run_async(), timeout=1)
    assert 'hidden-value' not in str(error.value)
    assert instance._runner is None
    http.request.assert_called_once()


async def test_account_change_does_not_switch_running_bot_identity():
    from langbot.pkg.platform.adapters.gwpad.client import GWPadLoginBlocked

    instance = bot()
    instance._client.account = AsyncMock(return_value='different')
    instance._client.connect = AsyncMock()
    with pytest.raises(GWPadLoginBlocked):
        await asyncio.wait_for(instance.run_async(), timeout=1)
    instance._client.connect.assert_not_called()
    assert instance.bot_account_id == 'me'


async def test_group_mention_and_quote_policy_sends_notice_once():
    from types import SimpleNamespace

    from langbot.pkg.message_policy.runtime import MessagePolicyRuntime

    instance = bot()
    policy = MessagePolicyRuntime(None, {'output': {'misc': {'at-sender': True, 'quote-origin': True}}})
    event = await received(instance._client, sample(message_context={'mentioned_user_ids': ['me']}), MID)
    source = event.to_legacy_event()
    members = {
        'NewChatroomData': {
            'ChatRoomMember': [
                {'UserName': 'user', 'DisplayName': '张三', 'NickName': 'Zhang'},
                {'UserName': 'other', 'NickName': '李四'},
            ]
        }
    }
    instance._client.request = AsyncMock(side_effect=[members, {'new_msg_id': MID}, {'new_msg_id': MID}])
    notice = policy.build_notice(source, '服务暂不可用')
    await policy.send_notice(SimpleNamespace(adapter=instance, message_event=source), notice)
    reply = msg.MessageChain([msg.Plain(text='你好')])
    policy.mention_sender(source, reply)
    await instance.reply_message(source, reply, quote_origin=policy.quote_origin)
    assert instance._client.request.await_args_list == [
        call('/Group/GetChatRoomMemberDetail', {'QID': ROOM}),
        call('/Msg/SendTxt', {'ToWxid': ROOM, 'Content': '@张三 服务暂不可用', 'Type': 1, 'At': 'user'}),
        call('/Msg/SendTxt', {'ToWxid': ROOM, 'Content': '@张三 你好', 'Type': 1, 'At': 'user'}),
    ]


async def test_mentions_use_structured_ids_and_ignore_private_or_malformed_fields():
    client = bot()._client
    for chat, ids, targets in [
        (ROOM, ['me', 'me', None, '', 'someone'], ['me', 'someone']),
        (ROOM, 'me', []),
        ('user', ['me'], []),
    ]:
        event = await received(client, sample(chat, content='@me', message_context={'mentioned_user_ids': ids}), MID)
        assert [m.target for m in event.message_chain.root if isinstance(m, msg.At)] == targets


async def test_mention_lookup_failure_keeps_native_target_without_retrying_send():
    instance = bot()
    instance._client.request = AsyncMock(side_effect=[GWPadError('unavailable'), GWPadError('send failed')])
    chain = msg.MessageChain([msg.At(target='user'), msg.Plain(text='Hello')])
    with pytest.raises(GWPadError, match='send failed'):
        await instance.send_message('group', ROOM, chain)
    assert instance._client.request.await_args_list == [
        call('/Group/GetChatRoomMemberDetail', {'QID': ROOM}),
        call('/Msg/SendTxt', {'ToWxid': ROOM, 'Content': '@user Hello', 'Type': 1, 'At': 'user'}),
    ]


async def test_multiple_mentions_reuse_one_lookup_and_are_scoped_by_room():
    instance = bot()
    other = 'other@chatroom'
    instance._client.request = AsyncMock(
        side_effect=[
            {'member_data': {'chatroom_member_list': [{'user_name': 'user', 'nick_name': '张三'}]}},
            {'new_msg_id': MID},
            {'NewChatroomData': {'ChatRoomMember': [{'UserName': 'user', 'NickName': '另一个群名'}]}},
            {'new_msg_id': MID},
        ]
    )
    chain = msg.MessageChain(
        [msg.At(target='user'), msg.At(target='user'), msg.At(target='other', display='李四'), msg.Plain(text='你好')]
    )
    for room in (ROOM, other):
        await instance.send_message('group', room, chain)
    assert instance._client.request.await_args_list == [
        call('/Group/GetChatRoomMemberDetail', {'QID': ROOM}),
        call('/Msg/SendTxt', {'ToWxid': ROOM, 'Content': '@张三 @李四 你好', 'Type': 1, 'At': 'user,other'}),
        call('/Group/GetChatRoomMemberDetail', {'QID': other}),
        call('/Msg/SendTxt', {'ToWxid': other, 'Content': '@另一个群名 @李四 你好', 'Type': 1, 'At': 'user,other'}),
    ]


async def test_quote_at_all_and_literal_at_text():
    instance = bot()
    instance._client.request = AsyncMock(return_value={'new_msg_id': MID})
    event = await received(instance._client, sample(), MID)
    await instance.reply_message(event, msg.MessageChain([msg.AtAll(), msg.Plain(text='hello')]), True)
    await instance.reply_message(event, msg.MessageChain([msg.Plain(text='@all hello')]), True)
    assert instance._client.request.await_args_list == [
        call('/Msg/SendTxt', {'ToWxid': ROOM, 'Content': '@所有人 hello', 'Type': 1, 'At': 'notify@all'}),
        call('/Msg/Quote', {'content': '@all hello', 'reply_context': sample()['reply_context']}),
    ]
    with pytest.raises(NotSupportedError):
        await instance.send_message('person', 'user', msg.MessageChain([msg.At(target='other')]))
    for target in ['x,y', 'x y', ROOM, 'notify@all']:
        with pytest.raises(ValueError):
            await instance.send_message('group', ROOM, msg.MessageChain([msg.At(target=target)]))
    assert instance._client.request.await_count == 2


@pytest.mark.parametrize('mode', ['local', 'cloud'])
async def test_directory_projection_and_room_scoping(mode):
    instance = bot(mode=mode, api_url='https://example.org', websocket_url='wss://example.org')
    request = instance._client.request = AsyncMock(
        side_effect=[
            {'groups': [ROOM, 'cold@chatroom', ROOM], 'items': [{'id': ROOM, 'name': '开发群', 'member_count': 12}]},
            {'ChatroomUserName': ROOM, 'NickName': '开发群', 'ChatRoomOwner': 'owner', 'Announcement': '更新'},
            {
                'ChatroomUserName': ROOM,
                'NewChatroomData': {
                    'ChatRoomMember': [
                        {
                            'UserName': 'user',
                            'NickName': 'Leo',
                            'DisplayName': '小李',
                            'BigHeadImgUrl': 'https://example.org/icon',
                        },
                        {'UserName': 'other', 'NickName': '老王'},
                    ]
                },
            },
            {
                'ContactList': [
                    {'UserName': {'string': 'other'}},
                    {
                        'UserName': {'string': 'user'},
                        'NickName': {'string': 'Leo'},
                        'Remark': {'string': '同事'},
                        'Ticket': 'secret',
                    },
                ]
            },
            {'ChatroomUserName': ROOM, 'NewChatroomData': {'ChatRoomMember': [{'UserName': 'other'}]}},
        ]
    )
    groups = await instance.get_group_list()
    assert [(g.id, g.name, g.member_count) for g in groups] == [
        (ROOM, '开发群', 12),
        ('cold@chatroom', 'cold@chatroom', None),
    ]
    group = await instance.get_group_info(ROOM)
    assert group.name == '开发群' and group.owner_id == 'owner' and group.description == '更新'
    members = await instance.get_group_member_list(ROOM)
    assert len(members) == 2 and members[1].display_name == '老王'
    members[0].user.nickname = 'mutation'
    member = await instance.get_group_member_info(ROOM, 'user')
    assert member.user.nickname == 'Leo' and member.display_name == '小李'
    event = await received(instance._client, sample(), MID)
    assert event.sender_member.display_name == '小李' and event.to_legacy_event().sender.member_name == '小李'
    user = await instance.get_user_info('user')
    assert user.id == 'user' and user.remark == '同事' and 'secret' not in str(user)
    with pytest.raises(GWPadError):
        await instance.get_group_member_info(ROOM, 'missing')
    with pytest.raises(ValueError):
        await instance.get_user_info('x,y')
    with pytest.raises(ValueError):
        await instance.get_group_info('friend')
    with pytest.raises(GWPadError):
        await instance.get_group_member_list('other@chatroom')
    assert request.await_args_list == [
        call('/Group/List'),
        call('/Group/GetChatRoomInfoDetail', {'QID': ROOM}),
        call('/Group/GetChatRoomMemberDetail', {'QID': ROOM}),
        call('/Friend/GetContractDetail', {'userName': 'user'}),
        call('/Group/GetChatRoomMemberDetail', {'QID': 'other@chatroom'}),
    ]


async def test_recall_uses_original_id_and_does_not_dispatch_a_chat_message():
    instance = bot()
    deleted, legacy = AsyncMock(), AsyncMock()
    instance.register_listener(events.MessageDeletedEvent, deleted)
    instance.register_listener(events.GroupMessage, legacy)

    def recall(mid, **values):
        ref = {'original_new_msg_id': MID, 'id_status': 'present', 'conversation_id': ROOM, **values}
        return sample(type=10002, new_msg_id=mid, system={'category': 'message_recalled', 'revoke': ref})

    await instance._handle_frame(
        frame(
            recall('31'),
            recall('32'),
            recall('33', conversation_id='other@chatroom'),
            recall('34', original_new_msg_id='34'),
            recall('35', id_status='invalid'),
            recall('36', original_new_msg_id='0'),
        )
    )
    deleted.assert_awaited_once()
    assert deleted.await_args.args[0].message_id == MID and deleted.await_args.args[0].chat_id == ROOM
    legacy.assert_not_called()


@pytest.mark.parametrize('ignore', [True, False])
async def test_service_message_filter_is_configurable(ignore):
    instance = bot(ignore_notices=ignore)
    listener = AsyncMock()
    instance.register_listener(events.MessageReceivedEvent, listener)
    await instance._handle_frame(
        frame(
            sample('gh_service', sender_id='gh_service'),
            sample(type=49, app={'category': 'red_packet_notice'}),
            sample(type=49, app={'category': 'payment_notice'}, new_msg_id='22'),
            sample(type=1, content='红包', new_msg_id='23'),
            sample(type=51, new_msg_id='24'),
        )
    )
    assert listener.await_count == (1 if ignore else 4)
    assert listener.await_args.args[0].message_id == '23'


async def test_rich_messages_and_voice_transcript_exclude_secret_fields():
    client = bot()._client
    client.request = AsyncMock()
    for item, expected in [
        (sample(type=42, contact_card={'nick_name': '测试', 'anti_spam_ticket': 'secret'}), '[名片] 测试'),
        (
            sample(type=48, location={'poi_name': '公园', 'label': '花园路', 'latitude': 0, 'longitude': 120}),
            '[位置] 公园 · 花园路 · 0, 120',
        ),
        (
            sample(
                type=49, app={'finder_feed': {'nickname': '甲', 'description': '标题', 'download_context': 'secret'}}
            ),
            '[视频号] 甲 · 标题',
        ),
        (
            sample(
                type=49, app={'category': 'chat_history', 'title': '小组', 'description': '你好', 'raw_xml': 'secret'}
            ),
            '[聊天记录] 小组\n你好',
        ),
        (
            sample(
                type=34,
                voice={'transcript': '早上好', 'transcription_complete': True, 'download_context': {'key': 'secret'}},
            ),
            '早上好',
        ),
    ]:
        event = await received(client, item, MID)
        assert event.message_chain.root[-1].text == expected
        assert 'secret' not in str(event.message_chain)
    client.request.assert_not_called()


async def test_native_mini_program_round_trip():
    app = {
        'category': 'mini_program',
        'title': '小程序',
        'mini_program': {'app_id': 'wx_app', 'username': 'test@app', 'page_path': 'pages/index', 'share_id': 'private'},
    }
    instance = bot()
    event = await received(instance._client, sample(type=49, app=app), MID)
    mini = event.message_chain.root[-1]
    assert isinstance(mini, msg.WeChatMiniPrograms)
    payload = await outgoing(ROOM, event.message_chain, None)
    assert payload == [
        (
            '/Msg/SendAppMessage',
            {
                'items': [
                    {
                        'toUserId': ROOM,
                        'kind': 'mini_program',
                        'miniProgram': {
                            'appId': 'wx_app',
                            'username': 'test@app',
                            'pagePath': 'pages/index',
                            'title': '小程序',
                        },
                    }
                ]
            },
        )
    ]
    with pytest.raises(NotSupportedError):
        await outgoing(ROOM, event.message_chain, sample()['reply_context'])


@pytest.mark.parametrize('kind', [43, 62])
async def test_video_chunks_advance_by_returned_bytes(kind):
    client = bot()._client
    client.request = AsyncMock(
        side_effect=[
            {
                'BaseResponse': {'ret': 0},
                'msgId': 7,
                'totalLen': 5,
                'startPos': p,
                'data': {'buffer': base64.b64encode(b).decode(), 'iLen': len(b)},
            }
            for p, b in [(0, b'abc'), (3, b'de')]
        ]
    )
    video = {
        'data_len': 5,
        'download_context': {'endpoint': 'https://untrusted.invalid', 'msg_id': 7, 'data_len': 5, 'to_wxid': ROOM},
    }
    event = await received(client, sample(type=kind, video=video), MID)
    file = event.message_chain.root[-1]
    assert (
        isinstance(file, msg.File)
        and file.name == 'video.mp4'
        and file.size == 5
        and base64.b64decode(file.base64) == b'abcde'
    )
    assert [c.args[1]['section'] for c in client.request.await_args_list] == [
        {'start_pos': 0, 'data_len': 5},
        {'start_pos': 3, 'data_len': 2},
    ]
    assert all(
        c.args[0] == '/Tools/DownloadVideo' and 'endpoint' not in c.args[1] for c in client.request.await_args_list
    )


@pytest.mark.parametrize(
    'bad',
    [
        {'startPos': 1},
        {'msgId': 8},
        {'totalLen': 3},
        {'BaseResponse': {'ret': -2}},
        {'data': {'buffer': ''}},
        {'data': {'buffer': 'YWJj'}},
    ],
)
async def test_invalid_video_does_not_emit_partial_file(bad):
    client = bot()._client
    client.request = AsyncMock(return_value={'data': {'buffer': 'YWI='}, **bad})
    ctx = {'msg_id': 7, 'to_wxid': ROOM, 'data_len': 2}
    for value in (ctx, dict(ctx, to_wxid='other@chatroom'), dict(ctx, data_len=20_000_000)):
        e = await received(client, sample(type=43, video={'download_context': value}), MID)
        assert isinstance(e.message_chain.root[-1], msg.Unknown)
    assert client.request.await_count == 1


async def test_long_reply_preserves_characters_quote_and_native_targets():
    content = '段落。\n' * 3200 + '结尾'
    payloads = await outgoing(ROOM, msg.MessageChain([msg.Plain(text=content)]), sample()['reply_context'])
    assert payloads[0][0] == '/Msg/Quote' and len(payloads[0][1]['content']) <= 500
    assert all(path == '/Msg/SendTxt' and len(body['Content']) <= 6000 for path, body in payloads[1:])
    assert payloads[0][1]['content'] + ''.join(body['Content'] for _, body in payloads[1:]) == content
    chain = msg.MessageChain(
        [
            msg.At(target='u', display='甲'),
            msg.Plain(text='字' * 5996),
            msg.At(target='v', display='乙'),
            msg.Plain(text='好'),
        ]
    )
    payloads = await outgoing(ROOM, chain, sample()['reply_context'])
    assert [body['At'] for _, body in payloads] == ['u', 'v']
    assert payloads[1][1]['Content'] == '@乙 好'


async def test_send_chain_serializes_same_chat_only_and_stops_after_failure():
    instance = bot()
    entered, release = asyncio.Event(), asyncio.Event()
    order = []

    async def request(path, body):
        order.append(body['Base64'])
        if len(order) == 1:
            entered.set()
            await release.wait()
        return {'new_msg_id': MID}

    instance._client.request = request

    def chain(*data):
        return msg.MessageChain([msg.Image(base64=s) for s in data])

    first = asyncio.create_task(instance.send_message('group', ROOM, chain('YQ==', 'Yg==')))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(instance.send_message('group', ROOM, chain('Yw==')))
    await asyncio.wait_for(instance.send_message('person', 'user', chain('ZA==')), 1)
    assert order == ['YQ==', 'ZA==']
    release.set()
    await asyncio.gather(first, second)
    assert order == ['YQ==', 'ZA==', 'Yg==', 'Yw==']
    instance._client.request = AsyncMock(side_effect=GWPadError('failed'))
    with pytest.raises(GWPadError):
        await instance.send_message('group', ROOM, msg.MessageChain([msg.Plain(text='字' * 8000)]))
    assert instance._client.request.await_count == 1


@pytest.mark.parametrize('mode', ['local', 'cloud'])
async def test_gwpad_platform_actions(mode):
    instance = bot(mode=mode, api_url='https://example.org', websocket_url='wss://example.org')
    request = instance._client.request = AsyncMock(
        side_effect=[{'NewMsgId': int(MID)}, {'List': [{'new_msg_id': MID}]}]
    )
    video = {'target_id': ROOM, 'video_base64': 'YQ==', 'thumbnail_base64': 'Yg==', 'duration_seconds': 8}
    result = await instance.call_platform_api('send_video', video)
    assert result == {'message_id': MID}
    request.assert_awaited_once_with(
        '/Msg/SendVideo', {'ToWxid': ROOM, 'Base64': 'YQ==', 'ImageBase64': 'Yg==', 'PlayLength': 8}
    )
    location = {'target_id': 'user', 'latitude': -24.1, 'longitude': 115.9, 'label': 'A & B', 'name': 'A "park"'}
    assert await instance.call_platform_api('send_location', location) == {'message_id': MID}
    request.assert_awaited_with(
        '/Msg/ShareLocation',
        {'ToWxid': 'user', 'X': -24.1, 'Y': 115.9, 'Label': 'A &amp; B', 'Poiname': 'A &quot;park&quot;', 'Scale': 16},
    )
    for item in (
        {'duration_seconds': True},
        {'thumbnail_base64': ''},
        {'video_base64': '%%%'},
        {'target_id': 'a,b'},
        {'ToWxid': 'other'},
        {'reply_context': {}},
    ):
        with pytest.raises(ValueError):
            await instance.call_platform_api('send_video', video | item)
    for item in ({'latitude': float('nan')}, {'longitude': 181}, {'name': '\x00'}, {'latitude': True}, {'scale': -1}):
        with pytest.raises(ValueError):
            await instance.call_platform_api('send_location', location | item)
    with pytest.raises(NotSupportedError):
        await instance.call_platform_api('/Msg/SendVideo', video)
    assert request.await_count == 2


async def test_gwpad_text_and_location_share_a_per_chat_delay(monkeypatch):
    from types import SimpleNamespace
    from langbot.pkg.platform.adapters.gwpad import client

    instance = bot()
    instance._client.request = AsyncMock(return_value={})
    sleep = AsyncMock()
    monkeypatch.setattr(client, 'asyncio', SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(client, 'time', SimpleNamespace(monotonic=lambda: 10))
    await instance._client.send_payload(ROOM, '/Msg/ShareLocation', {})
    await instance._client.send_payload('user', '/Msg/SendTxt', {})
    await instance._client.send_payload(ROOM, '/Msg/SendVideo', {})
    sleep.assert_not_awaited()
    await instance._client.send_payload(ROOM, '/Msg/SendTxt', {})
    sleep.assert_awaited_once_with(pytest.approx(1.01))


async def test_gwpad_hd_fallback_uses_original_length():
    client = bot()._client
    client.request = AsyncMock(return_value={'data': {'buffer': 'YWI='}})
    image = {'data_len': 1, 'hd_data_len': 2, 'download_context': {'to_wxid': ROOM, 'msg_id': 12, 'data_len': 2}}
    assert await client.image(image, ROOM) == 'YWI='
    assert client.request.await_args.args[1]['data_len'] == 2


async def test_gwpad_incomplete_transcript_and_binary_context():
    client = bot()._client
    client.request = AsyncMock(return_value=b'a')
    voice = {
        'transcript': 'partial',
        'duration_ms': 1000,
        'download_context': {'chat_room_name': ROOM, 'new_msg_id': MID},
    }
    event = await received(client, sample(type=34, voice=voice), MID)
    assert isinstance(event.message_chain.root[-1], msg.Voice)
    for item in [
        sample(type=34, voice=dict(voice, data_length=20_000_000)),
        sample(type=34, voice=dict(voice, download_context={'new_msg_id': '77'})),
        sample(type=49, file={'download_context': {'user_name': 'other'}}),
        sample(type=49, file={'data_len': 2, 'download_context': {'user_name': ROOM}}),
    ]:
        assert isinstance((await received(client, item, MID)).message_chain.root[-1], msg.Unknown)
    assert client.request.await_count == 2


def roster(*members):
    return {
        'ChatroomUserName': ROOM,
        'NewChatroomData': {
            'MemberCount': len(members),
            'ChatRoomMember': [{'UserName': x, 'NickName': '同名', 'DisplayName': '小明'} for x in members],
        },
    }


async def test_roster_changes_baseline_replay_and_incomplete_lists():
    instance = bot(group_allowlist=ROOM, welcome_enabled=True, welcome_text='欢迎！')
    request = instance._client.request = AsyncMock(
        side_effect=[
            roster('me', 'old'),
            roster('me', 'old', 'new'),
            {'new_msg_id': '40'},
            roster('me', 'new'),
            roster('me', 'new'),
            roster('me', 'late'),
        ]
    )
    joined, left = AsyncMock(), AsyncMock()
    instance.register_listener(events.MemberJoinedEvent, joined)
    instance.register_listener(events.MemberLeftEvent, left)
    await instance._policy.refresh(instance, ROOM)
    joined.assert_not_called()
    start = sample(type=10000, content='收到一条微信系统通知', system={'xml_fields': {'msg': '小明邀请小明加入了群聊'}})
    await instance._handle_frame(frame(start, start, sample(new_msg_id='70', type=10002, content='小明退出了群聊')))
    joined.assert_awaited_once()
    assert joined.await_args.args[0].member.id == 'new'
    left.assert_awaited_once()
    assert left.await_args.args[0].member.id == 'old'
    assert request.await_args_list[2] == call(
        '/Msg/SendTxt', {'ToWxid': ROOM, 'Type': 1, 'At': 'new', 'Content': '@小明 欢迎！'}
    )
    await instance._policy.refresh(instance, ROOM)
    instance._policy.reset()
    await instance._policy.refresh(instance, ROOM)
    assert request.await_count == 6
    joined.assert_awaited_once()
    invalid = roster('me')
    invalid['NewChatroomData']['MemberCount'] = 3
    instance._client.request = AsyncMock(return_value=invalid)
    with pytest.raises(GWPadError):
        await instance._policy.refresh(instance, ROOM)
    left.assert_awaited_once()


async def test_group_rules_admin_identity_dedup_and_no_leak():
    import time

    instance = bot(group_allowlist=ROOM, admin_ids='user')
    request = instance._client.request = AsyncMock(return_value={})
    listener = AsyncMock()
    instance.register_listener(events.MessageReceivedEvent, listener)
    now = int(time.time())
    cmd = sample('user', created_at=now, content='/gwpad welcome on')
    await instance._handle_frame(
        frame(
            dict(cmd, sender_id='other'),
            dict(cmd, created_at=1),
            dict(cmd, recipient_id='other'),
            dict(cmd, is_group=True, conversation_id=ROOM),
            sample(chat='other@chatroom', is_group=True),
        )
    )
    request.assert_not_called()
    listener.assert_not_called()
    assert not instance._policy.welcome
    await instance._handle_frame(frame(cmd, cmd))
    request.assert_awaited_once()
    assert instance._policy.welcome and request.await_args.args[1]['ToWxid'] == 'user'
    for chat in ('other@chatroom', 'no@chatroom'):
        with pytest.raises(GWPadError):
            await instance.send_message('group', chat, msg.MessageChain([msg.Plain(text='x')]))
        with pytest.raises(GWPadError):
            await instance.call_platform_api(
                'send_location', {'target_id': chat, 'label': 'x', 'latitude': 0, 'longitude': 0}
            )
    instance._policy.command('/gwpad group del ' + ROOM)
    assert not instance._policy.allowed(ROOM)
    instance._policy.command('/gwpad group add ' + ROOM)
    assert instance._policy.allowed(ROOM)
    instance._policy.command('/gwpad mode at')
    await instance._handle_frame(
        frame(sample(), sample(new_msg_id='2', message_context={'mentioned_user_ids': ['me']}))
    )
    listener.assert_awaited_once()
    assert listener.await_args.args[0].message_id == '2'


async def test_idle_explicit_scope_fresh_activity_and_one_shot():
    import time

    with pytest.raises(ValueError):
        bot(group_allowlist=ROOM, proactive_groups='other@chatroom')
    instance = bot(group_allowlist=ROOM, proactive_groups=ROOM, proactive_text='今天怎么样？', idle_minutes=1)
    request = instance._client.request = AsyncMock(return_value={})
    p = instance._policy
    await instance._handle_frame(frame(sample()))
    assert not p.due
    m = sample(created_at=int(time.time()), new_msg_id='2')
    await instance._handle_frame(frame(m))
    await p.idle(instance)
    request.assert_not_called()
    p.due[ROOM] = 0
    await p.idle(instance)
    await p.idle(instance)
    request.assert_awaited_once()
    assert request.await_args.args[1]['Content'] == '今天怎么样？'
    await instance._handle_frame(frame(m))
    assert not p.due
    p.command('/gwpad proactive off')
    await instance._handle_frame(frame(dict(m, new_msg_id='3')))
    assert not p.due


async def test_real_silk_segments_and_auto_thumbnail(tmp_path):
    import wave
    import subprocess
    from langbot.pkg.platform.adapters.gwpad.media_tools import _ffmpeg

    pilk = pytest.importorskip('pilk')
    pytest.importorskip('imageio_ffmpeg')
    instance = bot()
    wav = tmp_path / 'audio.wav'
    with wave.open(str(wav), 'wb') as f:
        f.setparams((1, 2, 8000, 0, 'NONE', 'NONE'))
        f.writeframes(bytes(59 * 16000))
    chain = msg.MessageChain([msg.Voice(base64=base64.b64encode(wav.read_bytes()).decode())])
    chunks = await outgoing(ROOM, chain, sample()['reply_context'], client=instance._client)
    assert [body['VoiceTime'] for path, body in chunks] == [58000, 1000]
    assert 'reply_context' in chunks[0][1] and 'reply_context' not in chunks[1][1]
    for path, body in chunks:
        assert path == '/Msg/SendVoice' and body['Type'] == 4
        silk = tmp_path / 'audio.silk'
        silk.write_bytes(base64.b64decode(body['Base64']))
        assert silk.read_bytes().startswith(b'\x02#!SILK_V3')
        assert pilk.get_duration(str(silk)) == body['VoiceTime']
    video = tmp_path / 'clip.mp4'
    subprocess.run(
        [
            _ffmpeg(),
            '-loglevel',
            'error',
            '-f',
            'lavfi',
            '-i',
            'color=blue:size=64x80:rate=10',
            '-t',
            '1.4',
            '-c:v',
            'mpeg4',
            str(video),
        ],
        check=True,
    )
    payload = {'target_id': ROOM, 'video_base64': base64.b64encode(video.read_bytes()).decode()}
    request = instance._client.request = AsyncMock(return_value={'newMsgId': MID})
    assert await instance.call_platform_api('send_video', payload) == {'message_id': MID}
    body = request.await_args.args[1]
    assert body['PlayLength'] == 2 and base64.b64decode(body['ImageBase64']).startswith(b'\xff\xd8')
    assert 'thumbnail_base64' not in payload


@pytest.mark.parametrize('failure', ['none', 'length', 'offset', 'object', 'truncated', 'foreign', 'mp4', 'error'])
async def test_channel_video_gateway_range_and_integrity(tmp_path, monkeypatch, failure):
    from langbot.pkg.platform.adapters.gwpad import channels

    monkeypatch.setattr(channels, 'CACHE', tmp_path)

    def box(tag, payload):
        return (len(payload) + 8).to_bytes(4, 'big') + tag + payload

    blob = box(b'ftyp', b'isom') + box(b'moov', b'info') + box(b'mdat', b'video')
    if failure == 'mp4':
        blob = b'X' * len(blob)
    body = {'Id': '14952622754502875552', 'ObjectNonceId': 'n', 'FinderUsername': 'test@finder'}
    feed = {
        'object_id': body['Id'],
        'nickname': 'test',
        'description': 'clip',
        'download_context': {'body': body, 'endpoint': 'https://bad.invalid'},
    }
    calls = []

    async def handler(req):
        calls.append(req.path)
        if req.method == 'POST':
            assert await req.json() == body
            url = '/api/Search/Channels/Media?download=1&media_token=temporary'
            media = {
                'media_type': 4,
                'download_size_bytes': len(blob) + (failure == 'length'),
                'download_url': ('https://bad.invalid' if failure == 'foreign' else '') + url,
            }
            if failure == 'error':
                media['download_error_code'] = 'SEARCH_MEDIA_INCOMPLETE'
            return web.json_response(
                result({'object_details': {'object_id': '5' if failure == 'object' else body['Id'], 'media': [media]}})
            )
        assert req.query.get('media_token') == 'temporary'
        start = int(req.headers['Range'][6:-1])
        end = min(start + 18, len(blob))
        data = blob[start:end]
        if failure == 'truncated':
            data = data[:-1]
        return web.Response(
            status=206,
            content_type='video/mp4',
            body=data,
            headers={'Content-Range': f'bytes {start + (failure == "offset")}-{end - 1}/{len(blob)}'},
        )

    app = web.Application()
    app.router.add_post('/api/Finder/GetCommentDetail', handler)
    app.router.add_get('/api/Search/Channels/Media', handler)
    async with TestServer(app) as server, ClientSession() as session:
        monkeypatch.setattr(httpclient, 'get_session', lambda: session)
        root = str(server.make_url('/')).rstrip('/')
        client = bot(mode='local', api_url=root, websocket_url=root.replace('http:', 'ws:'))._client
        event = await received(client, sample(type=49, app={'finder_feed': feed}), MID)
        last = event.message_chain.root[-1]
        assert 'temporary' not in str(event.message_chain)
        if failure == 'none':
            assert isinstance(last, msg.File) and Path(last.path).read_bytes() == blob
            assert calls == ['/api/Finder/GetCommentDetail'] + ['/api/Search/Channels/Media'] * 3
        else:
            assert isinstance(last, msg.Plain) and '暂不可用' in last.text
            assert not list(tmp_path.iterdir())
            if failure in ('foreign', 'object', 'error'):
                assert len(calls) == 1


async def test_gwpad_download_does_not_block_other_messages_and_respects_policy(monkeypatch):
    from langbot.pkg.platform.adapters.gwpad import channels

    started, finish = asyncio.Event(), asyncio.Event()

    async def download(client, feed, mid):
        started.set()
        await finish.wait()
        return msg.File(id=mid, name='clip.mp4')

    monkeypatch.setattr(channels, 'download', download)
    instance = bot(group_allowlist=ROOM)
    instance._cards = asyncio.Queue(maxsize=16)
    listener = AsyncMock()
    instance.register_listener(events.MessageReceivedEvent, listener)
    worker = asyncio.create_task(instance._consume_cards(instance._cards))
    try:
        card = sample(type=49, app={'finder_feed': {'object_id': '123'}})
        await instance._handle_frame(frame(card, card))
        await asyncio.wait_for(started.wait(), 1)
        await instance._handle_frame(frame(sample(new_msg_id='302')))
        listener.assert_awaited_once()
        assert listener.await_args.args[0].message_id == '302'
        instance._policy.command('/gwpad group del ' + ROOM)
        finish.set()
        await asyncio.wait_for(instance._cards.join(), 1)
        listener.assert_awaited_once()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_voice_without_optional_codec_preserves_supported_native_audio(monkeypatch):
    from langbot.pkg.platform.adapters.gwpad import message_converter
    from langbot.pkg.platform.adapters.gwpad.media_tools import GWPadMediaDependencyError

    client = bot()._client
    unavailable = GWPadMediaDependencyError('Install FFmpeg')
    monkeypatch.setattr(message_converter, 'voice_segments', AsyncMock(side_effect=unavailable))
    amr = base64.b64encode(b'#!AMR\nvoice').decode()
    payloads = await outgoing(ROOM, msg.MessageChain([msg.Voice(base64=amr, length=2)]), None, client=client)
    assert payloads == [('/Msg/SendVoice', {'ToWxid': ROOM, 'Base64': amr, 'Type': 0, 'VoiceTime': 2000})]
    with pytest.raises(GWPadMediaDependencyError):
        await outgoing(ROOM, msg.MessageChain([msg.Voice(base64=amr)]), None, client=client)
    unknown = base64.b64encode(b'unknown media').decode()
    with pytest.raises(GWPadMediaDependencyError):
        await outgoing(ROOM, msg.MessageChain([msg.Voice(base64=unknown, length=2)]), None, client=client)


async def test_send_gif_requires_confirmed_receipt_and_preserves_account_scope():
    from langbot.pkg.platform.adapters.gwpad.client import GWPadError, unpack

    adapter = bot(group_allowlist=ROOM)
    data = 'R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7'
    params = {'target_id': ROOM, 'gif_base64': data}
    with pytest.raises(ValueError):
        await adapter.call_platform_api('send_gif', {**params, 'gif_base64': 'aGVsbG8='})
    request = AsyncMock()
    adapter._client.request = request
    with pytest.raises(GWPadError):
        await adapter.call_platform_api('send_gif', {**params, 'target_id': 'other@chatroom'})
    request.assert_not_called()

    request.return_value = {'message_id': MID, 'accepted': True, 'upload_complete': True}
    receipt = await adapter.call_platform_api('send_gif', params)
    assert receipt == {'message_id': MID, 'accepted': True, 'upload_complete': True}
    request.assert_awaited_once_with('/Msg/SendEmoji', {'ToWxid': ROOM, 'EmojiBase64': data})

    for partial in ({'accepted': False}, {'accepted': True, 'upload_complete': False}, {}):
        request.return_value = partial
        with pytest.raises(GWPadError):
            await adapter.call_platform_api('send_gif', params)
    assert request.await_count == 4
    with pytest.raises(GWPadError, match='EMOJI_GIF_BUDGET_EXCEEDED'):
        unpack({'Code': -9, 'Success': False, 'CodeValue': 'EMOJI_GIF_BUDGET_EXCEEDED'})


@pytest.mark.parametrize('switch_account', [False, True])
async def test_open_socket_detects_lost_or_changed_wechat_account(monkeypatch, switch_account):
    from langbot.pkg.platform.adapters.gwpad import adapter as adapter_module
    from langbot.pkg.platform.adapters.gwpad.client import GWPadLoginBlocked, GWPadPending

    monkeypatch.setattr(adapter_module, 'ACCOUNT_CHECK_INTERVAL', 0.01)
    instance = bot()
    instance.bot_account_id = 'me'
    reader_closed = asyncio.Event()

    class OpenSocket:
        async def __aiter__(self):
            try:
                await asyncio.Event().wait()
                yield None
            finally:
                reader_closed.set()

    if switch_account:
        instance._client.account = AsyncMock(return_value='other-account')
        expected = GWPadLoginBlocked
    else:
        instance._client.account = AsyncMock(side_effect=GWPadPending('offline'))
        expected = GWPadPending

    with pytest.raises(expected):
        await asyncio.wait_for(
            instance._run_socket(OpenSocket(), asyncio.Queue(maxsize=1), asyncio.Event()), timeout=1
        )
    instance._client.account.assert_awaited_once()
    assert instance.bot_account_id == 'me'
    assert reader_closed.is_set()


async def test_full_channels_queue_delivers_summary_and_following_text():
    instance = bot()
    instance._cards = asyncio.Queue(maxsize=1)
    # Keep the queue full without starting the download worker.
    instance._cards.put_nowait(({}, ('user', 'older-card')))
    delivered = []

    async def listener(event, _adapter):
        delivered.append(event)

    instance.register_listener(events.EBAEvent, listener)
    card = sample('user')
    card.update(
        type=49,
        app={'title': '测试视频', 'finder_feed': {'nickname': '作者', 'object_id': '42'}},
    )
    plain = sample(ROOM, content='下一条文字')
    await asyncio.wait_for(instance._handle_frame(frame(card, plain)), timeout=1)
    assert [event.chat_id for event in delivered] == ['user', ROOM]
    assert any(part.text == '[视频号] 作者 · 测试视频' for part in delivered[0].message_chain if isinstance(part, msg.Plain))
    assert any(part.text == '下一条文字' for part in delivered[1].message_chain if isinstance(part, msg.Plain))
    assert instance._cards.qsize() == 1


async def test_incomplete_chain_keeps_accepted_receipts_and_stops_later_sends():
    from langbot.pkg.platform.adapters.gwpad.api_impl import GWPadPartialSendError
    from langbot.pkg.platform.adapters.gwpad.client import GWPadError

    instance = bot()
    instance._client.send_payload = AsyncMock(
        side_effect=[
            {'BaseResponse': {'ret': 0}, 'Newmsgid': int(MID), 'ToUserName': {'string': ROOM}},
            GWPadError('untrusted upstream detail', gateway_code='IMAGE_DELIVERY_UNCERTAIN'),
        ]
    )
    chain = msg.MessageChain([msg.Image(base64='YQ=='), msg.Image(base64='Yg=='), msg.Plain(text='later')])
    with pytest.raises(GWPadPartialSendError) as failure:
        await instance.send_message('group', ROOM, chain)

    assert failure.value.message_ids == (MID,)
    assert (failure.value.failed_index, failure.value.total) == (2, 3)
    assert 'IMAGE_DELIVERY_UNCERTAIN' in str(failure.value)
    assert 'untrusted upstream detail' not in str(failure.value)
    assert instance._client.send_payload.await_count == 2


@pytest.mark.parametrize(
    'receipt',
    [
        {'BaseResponse': {'ret': -1}, 'Newmsgid': 1},
        {'List': [{'Ret': -1, 'NewMsgId': 1}]},
        {'items': [{'success': True, 'receipt': {'toUserId': 'wrong-room', 'newMessageId': '1'}}]},
        {'List': []},
        {'items': [{'success': True, 'receipt': None}]},
    ],
)
async def test_rejected_or_mismatched_reply_is_not_treated_as_sent(receipt):
    instance = bot()
    instance._client.send_payload = AsyncMock(return_value=receipt)
    with pytest.raises(GWPadError):
        await instance.send_message('group', ROOM, msg.MessageChain([msg.Image(base64='YQ==')]))
    instance._client.send_payload.assert_awaited_once()
