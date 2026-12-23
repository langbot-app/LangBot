"""Message webhooks acknowledge accepted work without waiting on the Runner."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.libs.qq_official_api.api import QQOfficialClient
from langbot.libs.wecom_api.api import WecomClient

pytestmark = pytest.mark.asyncio


async def assert_acknowledged_while_processing(call, expected, handlers):
    started, finish, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow(event):
        started.set()
        await finish.wait()
        finished.set()

    handlers(slow)
    task = asyncio.create_task(call())
    await asyncio.wait_for(started.wait(), 1)
    assert await asyncio.wait_for(task, 2) == expected
    finish.set()
    await asyncio.wait_for(finished.wait(), 1)
    await asyncio.sleep(0)


async def test_wecom_callback_is_acknowledged_before_the_answer(monkeypatch):
    client = WecomClient('corp', 's', 't', 'a' * 43, 'c', AsyncMock(), unified_mode=True)
    crypt = SimpleNamespace(DecryptMsg=lambda *args: (0, '<xml/>'))
    monkeypatch.setattr('langbot.libs.wecom_api.api.WXBizMsgCrypt', lambda *args: crypt)
    client.get_message = AsyncMock(return_value={'MsgType': 'text', 'Content': 'hi', 'MsgId': 1})

    async def body():
        return b'x'

    await assert_acknowledged_while_processing(
        lambda: client.handle_unified_webhook(SimpleNamespace(method='POST', args={}, data=body())),
        'success',
        lambda handler: client.on_message('text')(handler),
    )


async def test_qq_official_callback_is_acknowledged_before_the_answer():
    client = QQOfficialClient('s', 't', '1', AsyncMock(), unified_mode=True)
    payload = b'{"op":0,"id":"e","t":"C2C_MESSAGE_CREATE","d":{"id":"m","content":"hi","author":{"user_openid":"u"}}}'

    await assert_acknowledged_while_processing(
        lambda: client.handle_unified_webhook(SimpleNamespace(get_data=AsyncMock(return_value=payload))),
        {'code': 0, 'message': 'success'},
        lambda handler: client.on_message('C2C_MESSAGE_CREATE')(handler),
    )


async def test_lark_acknowledges_while_processing():
    import json
    from langbot.pkg.platform.adapters.lark.adapter import LarkAdapter

    adapter = LarkAdapter.model_construct(config={'verification-token': 'x'}, logger=AsyncMock())
    raw = {
        'schema': '2.0',
        'header': {'event_type': 'im.message.receive_v1', 'token': 'x'},
        'event': {'message': {'message_id': 'm'}, 'sender': {}},
    }
    req = SimpleNamespace(get_data=AsyncMock(return_value=json.dumps(raw).encode()))
    await assert_acknowledged_while_processing(
        lambda: adapter.handle_unified_webhook('b', '', req),
        {'code': 200, 'message': 'ok'},
        lambda f: object.__setattr__(adapter, '_handle_message_event', f),
    )


async def test_webhook_capacity_is_bounded_and_shutdown_cancels_pending():
    from contextvars import ContextVar
    from langbot.libs.webhook_tasks import WebhookTasks

    work = WebhookTasks(limit=1)
    request = ContextVar('request', default=None)
    request.set('caller')
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def handle(event):
        assert request.get() is None
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    assert work.submit(handle, 1, None)
    await asyncio.wait_for(started.wait(), 1)
    assert not work.submit(handle, 2, None)
    await work.close()
    assert stopped.is_set() and not work.pending
