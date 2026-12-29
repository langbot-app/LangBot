"""Local recording peers shared by IM semantic tests and capacity probes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from linebot.v3.webhooks import TextMessageContent
from langbot.pkg.platform.adapters.line.message_converter import LineMessageConverter
from langbot_plugin.api.entities.builtin.platform import message as pm

from langbot.libs.slack_api.media import send_chain
from langbot.pkg.platform.adapters.kook.api_impl import KookAPIMixin
from langbot.pkg.platform.adapters.lark.adapter import LarkAdapter
from langbot.pkg.platform.adapters.lark.message_converter import LarkMessageConverter
from langbot.pkg.platform.sources.matrix import MatrixAdapter, MatrixMessageConverter
from langbot.libs.wecom_ai_bot_api.ws_client import WecomBotWsClient
from langbot.pkg.platform.adapters.wecombot.adapter import WecomBotAdapter


def chain(*parts):
    return pm.MessageChain([pm.Plain(text=part) for part in parts])


def units(text):
    return len(text.encode('utf-16-le')) // 2


async def slack_posts(*parts):
    send = AsyncMock(return_value={'ok': True, 'ts': '2'})
    bot = SimpleNamespace(client=SimpleNamespace(chat_postMessage=send))
    await send_chain(bot, 'channel', 'C42', chain(*parts), thread_ts='1')
    assert send.await_count
    assert all(c.kwargs['channel'] == 'C42' and c.kwargs['thread_ts'] == '1' for c in send.await_args_list)
    return [c.kwargs['text'] for c in send.await_args_list]


async def kook_posts(text):
    post = AsyncMock(return_value={'data': {'msg_id': '1'}})
    await KookAPIMixin.send_message(SimpleNamespace(_request=post), 'channel', '42', chain(text))
    assert post.await_count
    bodies = []
    for call in post.await_args_list:
        assert call.args == ('POST', '/message/create')
        payload = call.kwargs['json']
        assert payload['type'] == 1 and payload['target_id'] == '42'
        bodies.append(payload['content'])
    return bodies


async def lark_payloads(text, mention):
    message = chain(text)
    if mention:
        message.append(pm.At(target='ou_parcel'))
    body, media = await LarkMessageConverter.yiri2target(message, None)
    return LarkAdapter._outbound_payloads(None, body, media)


async def matrix_payloads(text):
    send = AsyncMock()
    client = SimpleNamespace(room_send=send)
    for part in await MatrixMessageConverter.yiri2target(chain(text), client):
        await MatrixAdapter._send_component(SimpleNamespace(client=client), '!room', part, reply_to='$parent')
    assert send.await_count
    return [request.kwargs['content'] for request in send.await_args_list]


async def wecom_bot_posts(text):
    send = AsyncMock(return_value={'errcode': 0})

    class LocalClient:
        send_message = WecomBotWsClient.send_message
        _send_reply = send

    peer = SimpleNamespace(
        bot=LocalClient(),
        config={},
        _join_text_components=WecomBotAdapter._join_text_components,
        _iter_media_components=WecomBotAdapter._iter_media_components,
    )
    await WecomBotAdapter.send_message(peer, 'group', 'room', chain(text))
    chunks = []
    for call in send.await_args_list:
        _, body = call.args
        assert call.kwargs['cmd'] == 'aibot_send_msg'
        assert body['msgtype'] == 'markdown' and body['chatid'] == 'room'
        chunks.append(body['markdown']['content'])
    return chunks


async def line_mentions(prefix, label, suffix):
    text = prefix + label + suffix
    message = TextMessageContent.from_dict(
        {
            'id': '42',
            'type': 'text',
            'quoteToken': 'unused',
            'text': text,
            'mention': {
                'mentionees': [
                    {'index': units(prefix), 'length': units(label), 'type': 'user', 'userId': 'Ubot', 'isSelf': True}
                ]
            },
        }
    )
    received = await LineMessageConverter.target2yiri(
        SimpleNamespace(message=message, timestamp=1700000000000), bot_account_id='Ubot'
    )
    expected = [('text', prefix), ('at', 'Ubot', label[1:])]
    if suffix:
        expected.append(('text', suffix))
    actual = []
    for part in received:
        if isinstance(part, pm.Source):
            continue
        if isinstance(part, pm.At):
            actual.append(('at', part.target, part.display))
        else:
            assert isinstance(part, pm.Plain)
            actual.append(('text', part.text))
    return actual, expected
