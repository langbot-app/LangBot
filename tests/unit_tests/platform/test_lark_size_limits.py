"""Feishu refuses a request body over 150 KB for a text message and 30 KB for a post (error 230025)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from lark_oapi.core.json import JSON

from langbot.pkg.platform.adapters.lark.adapter import LarkAdapter
from langbot.pkg.platform.adapters.lark.message_converter import LarkMessageConverter
from langbot_plugin.api.entities.builtin.platform import message as platform_message

LIMITS = {'text': 150 * 1024, 'post': 30 * 1024}


async def _send(*components) -> list[tuple[str, dict]]:
    """Send the components and return the type and content of each request, after a check of its size."""
    response = SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id='om_1'))
    create = AsyncMock(return_value=response)
    adapter = LarkAdapter.model_construct(message_converter=LarkMessageConverter)
    object.__setattr__(
        adapter,
        'api_client',
        SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(acreate=create)))),
    )
    await adapter.send_message('group', 'oc_1', platform_message.MessageChain(list(components)))

    sent = []
    for call in create.await_args_list:
        # The same encoding as lark_oapi.core.http.Transport.aexecute.
        body = json.loads(JSON.marshal(call.args[0].body))
        size = len(httpx.Request('POST', 'https://open.feishu.cn', json=body).content)
        assert size <= LIMITS[body['msg_type']]
        sent.append((body['msg_type'], json.loads(body['content'])))
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize('piece', ['中', 'a', '"', '\\', '😀', 'line of text\n'])
async def test_long_text_is_sent_in_several_messages(piece):
    text = (piece * (400 * 1024 // len(piece.encode()))).strip()
    sent = await _send(platform_message.Plain(text=text))
    assert len(sent) > 1
    assert {msg_type for msg_type, _ in sent} == {'text'}
    assert ''.join(content['text'] for _, content in sent) == text
    if piece.endswith('\n'):
        assert all(content['text'].endswith('\n') for _, content in sent[:-1])


@pytest.mark.asyncio
@pytest.mark.parametrize('piece', ['中', '"', '\\', '😀', 'line of text\n'])
async def test_long_text_with_a_mention_is_sent_in_several_posts(piece):
    text = (piece * (70 * 1024 // len(piece.encode()))).strip()
    sent = await _send(platform_message.At(target='ou_1'), platform_message.Plain(text=text))
    assert len(sent) > 1
    assert {msg_type for msg_type, _ in sent} == {'post'}
    elements = [[ele for row in content['zh_Hans']['content'] for ele in row] for _, content in sent]
    assert [ele['tag'] for ele in elements[0]] == ['at', 'md']
    assert [ele['tag'] for post in elements[1:] for ele in post] == ['md'] * (len(sent) - 1)
    assert ''.join(ele.get('text', '') for post in elements for ele in post) == text


@pytest.mark.asyncio
async def test_paragraphs_are_shared_out_over_posts_without_a_cut():
    paragraphs = [f'{number} ' + '段' * 2000 for number in range(12)]
    sent = await _send(platform_message.Plain(text='\n\n'.join(paragraphs)), platform_message.At(target='ou_1'))
    rows = [content['zh_Hans']['content'] for _, content in sent]
    assert [len(post) for post in rows] == [4, 4, 4]
    assert [row[0]['text'] for post in rows for row in post] == paragraphs
    assert [ele for post in rows for row in post for ele in row if ele['tag'] == 'at'] == [rows[-1][-1][-1]]


@pytest.mark.asyncio
async def test_messages_within_the_limits_stay_whole():
    text = '中' * 48_000
    assert await _send(platform_message.Plain(text=text)) == [('text', {'text': text})]
    short = '中' * 9_000
    [(msg_type, content)] = await _send(platform_message.Plain(text=short), platform_message.AtAll())
    assert msg_type == 'post'
    assert content['zh_Hans']['content'] == [
        [{'tag': 'md', 'text': short}, {'tag': 'at', 'user_id': 'all', 'style': []}]
    ]
