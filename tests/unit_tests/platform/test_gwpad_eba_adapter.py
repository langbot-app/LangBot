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
    assert spec['platform_specific_apis'] == []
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
            await ws.send_str(frame(sample()))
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
            reply = await owner.reply_message(event.to_legacy_event(), msg.MessageChain([msg.Plain(text='ok')]))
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
