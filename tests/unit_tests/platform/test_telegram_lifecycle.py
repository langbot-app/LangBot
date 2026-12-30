"""Telegram adapter shutdown, using the real python-telegram-bot application."""

from __future__ import annotations

import asyncio
import json

import pytest
from telegram.ext import TypeHandler
from telegram.request import HTTPXRequest

from tests.unit_tests.platform.test_telegram_eba_adapter import make_adapter


@pytest.fixture
def telegram_api(monkeypatch):
    """Answer Bot API calls locally and record the method names."""
    calls = []

    async def do_request(self, url, method, *args, **kwargs):
        name = url.rsplit('/', 1)[-1]
        calls.append(name)
        if name == 'getUpdates':
            await asyncio.sleep(0.01)
            result = []
        else:
            result = {'id': 123456, 'is_bot': True, 'first_name': 'Bot', 'username': 'test_bot'}
        return 200, json.dumps({'ok': True, 'result': result}).encode()

    monkeypatch.setattr(HTTPXRequest, 'do_request', do_request)
    return calls


async def _wait_until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_kill_stops_polling_and_application(telegram_api):
    adapter = make_adapter()
    await adapter.run_async()
    await _wait_until(lambda: 'getUpdates' in telegram_api)

    assert await adapter.kill() is True

    assert not adapter.application.running
    assert not adapter.application.updater.running


@pytest.mark.asyncio
async def test_kill_succeeds_after_an_earlier_kill_timed_out(telegram_api):
    adapter = make_adapter()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def busy_handler(_update, _context):
        entered.set()
        await release.wait()

    adapter.application.add_handler(TypeHandler(object, busy_handler), group=-100)
    await adapter.run_async()
    await adapter.application.update_queue.put(object())
    await asyncio.wait_for(entered.wait(), timeout=5)

    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.kill(), timeout=0.5)

        # RuntimeBot retries kill() before it builds a replacement adapter.
        assert await asyncio.wait_for(adapter.kill(), timeout=5) is True
        assert not adapter.application.updater.running

        polled = telegram_api.count('getUpdates')
        await asyncio.sleep(0.1)
        assert telegram_api.count('getUpdates') == polled
    finally:
        release.set()
        if adapter.application.updater.running:
            await adapter.application.updater.stop()
