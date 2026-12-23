"""Exercise row locking on PostgreSQL instead of parameterizing SQLite-only writer checks."""

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from langbot.pkg.entity.persistence.event_log import EventLog
from langbot.pkg.entity.persistence.resource_url import ResourceURL
from langbot.pkg.persistence.resource_urls import refresh_images
from langbot.pkg.platform.adapters.aiocqhttp.image_urls import OneBotImageURLs
from tests.unit_tests.persistence.test_resource_urls import NEW, OLD, append, chain, database as database

pytestmark = [pytest.mark.asyncio, pytest.mark.daily_postgres]


@pytest.mark.parametrize('database', ['postgresql'], indirect=True)
@pytest.mark.parametrize(
    'fault',
    [pytest.param(x, marks=pytest.mark.contract('url_rollback_' + x)) for x in ('cancel', 'disconnect', 'error')],
)
async def test_refresh_interruption_releases_row_and_preserves_previous_url(database, fault):  # noqa: F811
    async with database.begin() as db:
        await append(db, 'entry')
        await db.execute(sa.update(ResourceURL).values(created_at=dt.datetime(2000, 1, 1)))
    entered, release = asyncio.Event(), asyncio.Event()

    async def lookup(name, **params):
        if name == 'get_version_info':
            return {'app_name': 'standard'}
        assert name == 'get_msg'
        entered.set()
        await release.wait()
        if fault == 'error':
            raise RuntimeError('upstream unavailable')
        return {'message': [{'type': 'image', 'data': {'file': 'one.jpg', 'url': NEW}}]}

    peer = SimpleNamespace(closed=False, call_action=AsyncMock(side_effect=lookup))
    peer.image_urls = OneBotImageURLs(peer)
    refresh = asyncio.create_task(refresh_images(database, peer, chain(message_id=42)))
    rows = sa.select(ResourceURL.url, ResourceURL.last_checked_at).with_for_update(skip_locked=True)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        async with database.begin() as db:
            assert await db.scalar(sa.select(ResourceURL.url)) == OLD
            assert (await db.execute(rows)).all() == []
        if fault == 'cancel':
            refresh.cancel()
        if fault == 'disconnect':
            peer.closed = True
        release.set()
        if fault == 'cancel':
            with pytest.raises(asyncio.CancelledError):
                await refresh
        elif fault == 'error':
            with pytest.raises(RuntimeError, match='upstream unavailable'):
                await refresh
        else:
            await refresh
    finally:
        release.set()
        refresh.cancel()
        await asyncio.gather(refresh, return_exceptions=True)

    async with database.begin() as db:
        assert (await db.execute(rows)).all() == [(OLD, None)]
        assert OLD in await db.scalar(sa.select(EventLog.input_json))

    async def recover(name, **params):
        if name == 'get_version_info':
            return {'app_name': 'standard'}
        return {'message': [{'type': 'image', 'data': {'file': 'one.jpg', 'url': NEW}}]}

    healthy = SimpleNamespace(closed=False, call_action=AsyncMock(side_effect=recover))
    healthy.image_urls = OneBotImageURLs(healthy)
    await asyncio.wait_for(refresh_images(database, healthy, chain(message_id=42)), 5)
    async with database.connect() as db:
        assert NEW in await db.scalar(sa.select(EventLog.input_json))
