from __future__ import annotations

import re
from unittest.mock import AsyncMock

import pytest

from langbot.libs.official_account_api.text_split import split_text
from langbot.pkg.platform.adapters.officialaccount.errors import OfficialAccountSendError
from tests.unit_tests.platform.test_officialaccount_longer_response_dispatch import make_client, post
from tests.unit_tests.platform.test_officialaccount_send_message import make_adapter, text_message

LIMIT = 2048
# 40 lines of 109 bytes
LONG_ANSWER = '\n'.join(f'{index:02d} {"你好" * 17} end' for index in range(40))


def sent_texts(service) -> list[str]:
    return [call.args[1] for call in service.send.await_args_list]


def callback_text(response: str) -> str:
    return re.search(r'<Content><!\[CDATA\[(.*?)\]\]></Content>', response, re.DOTALL).group(1)


@pytest.mark.parametrize(
    'text',
    [LONG_ANSWER, '你' * 3000, 'word ' * 1500, 'x' * 5000, '😀' * 1200, f'{"a" * 2046}\n{"b" * 2047}'],
)
def test_parts_fit_and_keep_the_text(text):
    parts = split_text(text)

    assert len(parts) > 1
    assert all(len(part.encode()) < LIMIT for part in parts)
    assert ''.join(''.join(parts).split()) == ''.join(text.split())


def test_a_part_ends_at_a_line_break():
    parts = split_text(LONG_ANSWER)

    assert '\n'.join(parts) == LONG_ANSWER
    assert all(part.endswith(' end') for part in parts)


@pytest.mark.parametrize('text', ['', 'short\nanswer', '你' * 682])
def test_a_text_within_the_limit_stays_one_message(text):
    assert split_text(text) == [text]


@pytest.mark.asyncio
async def test_auto_mode_sends_a_long_reply_as_several_messages():
    client = make_client(customer_service=True)
    client.customer_service.send = AsyncMock(return_value=0)

    assert await client.set_message('openid-1', 1001, LONG_ANSWER) is False

    texts = sent_texts(client.customer_service)
    assert all(len(text.encode()) < LIMIT for text in texts)
    assert '\n'.join(texts) == LONG_ANSWER
    assert client.msg_queue == {}


@pytest.mark.asyncio
async def test_auto_mode_queues_only_the_parts_that_were_not_sent():
    client = make_client(customer_service=True)
    client.customer_service.send = AsyncMock(side_effect=[0, 45047])

    assert await client.set_message('openid-1', 1001, LONG_ANSWER) is True

    queued = [item['content'] for item in client.msg_queue['openid-1']]
    assert '\n'.join([sent_texts(client.customer_service)[0], *queued]) == LONG_ANSWER


@pytest.mark.asyncio
async def test_passive_mode_returns_a_long_reply_part_by_part():
    client = make_client(customer_service=False, loading_message='loading')
    handler = AsyncMock()
    client.on_message('text')(handler)
    await post(client, 1001, 'question')
    await client.set_message('openid-1', 1001, LONG_ANSWER)

    texts = []
    while client.msg_queue.get('openid-1'):
        texts.append(callback_text(await post(client, 1002 + len(texts), 'more')))

    assert all(len(text.encode()) < LIMIT for text in texts)
    assert '\n'.join(texts) == LONG_ANSWER
    # Asking for the next part does not start a new answer.
    assert handler.await_count == 1


@pytest.mark.asyncio
async def test_send_message_splits_a_long_text():
    adapter = make_adapter()
    service = adapter.bot.customer_service
    service.send = AsyncMock(return_value=0)

    result = await adapter.send_message('person', 'openid-1', text_message(LONG_ANSWER))

    assert result.raw == {'errcode': 0}
    assert '\n'.join(sent_texts(service)) == LONG_ANSWER


@pytest.mark.asyncio
async def test_send_message_stops_at_the_first_refused_part():
    adapter = make_adapter()
    service = adapter.bot.customer_service
    service.send = AsyncMock(side_effect=[0, 45047, 0])

    with pytest.raises(OfficialAccountSendError):
        await adapter.send_message('person', 'openid-1', text_message(LONG_ANSWER))

    assert service.send.await_count == 2
