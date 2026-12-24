"""KOOK adapter startup and timestamp fallback (LANG-1245).

``pkg/platform/sources/`` is frozen; Rock approved this one fix there.
"""

import time
from unittest.mock import AsyncMock

import pytest

import langbot.pkg.platform.sources.kook as kook


@pytest.mark.asyncio
async def test_run_async_reaches_websocket_loop(monkeypatch):
    loop = AsyncMock()
    monkeypatch.setattr(kook.httpclient, 'get_session', lambda: None)
    monkeypatch.setattr(kook.KookAdapter, '_get_bot_user_info', AsyncMock(return_value={'id': '42'}))
    monkeypatch.setattr(kook.KookAdapter, '_websocket_loop', loop)
    logger = AsyncMock()
    adapter = kook.KookAdapter.model_construct(config={'token': 'x'}, logger=logger, bot_account_id='')

    await adapter.run_async()

    loop.assert_awaited_once()
    logger.error.assert_not_awaited()
    assert adapter.bot_account_id == '42'


@pytest.mark.asyncio
async def test_event_without_timestamp_uses_current_time():
    before = time.time()
    event = await kook.KookEventConverter.target2yiri(
        {'channel_type': 'PERSON', 'author_id': '1', 'target_id': '2', 'type': 1, 'content': 'hi', 'extra': {}}
    )

    assert before - 1 <= event.time <= time.time() + 1
