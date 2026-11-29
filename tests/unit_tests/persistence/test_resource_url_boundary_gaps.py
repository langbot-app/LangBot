"""Behavioral contracts closed by the persistence boundary mutation round.

Each test exercises a public persistence entrypoint with legal inputs; none of
them depends on a mutant identifier or on production implementation details.
"""

import asyncio
import datetime as dt
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.event_log import EventLog
from langbot.pkg.entity.persistence.resource_url import ResourceURL
from langbot.pkg.persistence.media import MediaReferenceJSON
from langbot.pkg.persistence.resource_urls import PREFIX, install, refresh_images, uninstall
from langbot.pkg.platform.adapters.aiocqhttp.image_urls import OneBotImageURLs


OLD = 'https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=one&rkey=old'
NEW = OLD.replace('rkey=old', 'rkey=new')


def chain(url=OLD, message_id=42):
    return [{'type': 'Source', 'id': message_id}, {'type': 'Image', 'image_id': 'one.jpg', 'url': url}]


async def append(db, identity, url=OLD):
    await db.execute(
        sa.insert(EventLog).values(
            event_id=identity,
            event_type='message.received',
            source='platform',
            workspace_id='workspace',
            bot_id='bot',
            input_json=json.dumps(chain(url)),
        )
    )


@pytest.fixture
async def engine(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "boundary.db"}')
    async with engine.begin() as db:
        await db.run_sync(ResourceURL.__table__.create)
        await db.run_sync(EventLog.__table__.create)
    yield engine
    await engine.dispose()


@pytest.mark.asyncio
async def test_json_payload_columns_reject_internal_references(engine):
    meta = sa.MetaData()
    payload = sa.Table(
        'json_payload',
        meta,
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('detail', MediaReferenceJSON),
    )
    async with engine.begin() as db:
        await db.run_sync(meta.create_all)
    foreign = PREFIX + str(uuid.uuid4())
    with pytest.raises(sa.exc.StatementError, match='Internal resource references'):
        async with engine.begin() as db:
            await db.execute(payload.insert().values(id=1, detail={'url': foreign}))


@pytest.mark.asyncio
async def test_uninstalled_engine_reads_literal_references(engine):
    async with engine.begin() as db:
        await append(db, 'a')
    uninstall(engine.sync_engine)
    try:
        async with engine.connect() as db:
            stored = (
                await db.execute(sa.select(EventLog.input_json).where(EventLog.event_id == 'a'))
            ).scalar_one()
    finally:
        install(engine.sync_engine)
    assert PREFIX in stored and OLD not in stored


@pytest.mark.asyncio
async def test_historical_payload_refresh_follows_canonical_chain(engine):
    async with engine.begin() as db:
        await append(db, 'a', OLD)
        await append(db, 'b', OLD + '&variant=two')
        await db.execute(sa.update(ResourceURL).values(created_at=dt.datetime(2000, 1, 1)))

    async def renewed(name, **params):
        if name == 'get_version_info':
            return {'app_name': 'standard'}
        assert name == 'get_msg'
        return {'message': [{'type': 'image', 'data': {'file': 'one.jpg', 'url': NEW}}]}

    peers = []
    for _ in range(2):
        peer = SimpleNamespace(closed=False, call_action=AsyncMock(side_effect=renewed))
        peer.image_urls = OneBotImageURLs(peer)
        peers.append(peer)
    # Two distinct source URLs converge on one target; the loser row keeps a
    # canonical pointer, which historical payloads written before the merge
    # still reference.
    await asyncio.gather(
        refresh_images(engine, peers[0], chain(OLD)),
        refresh_images(engine, peers[1], chain(OLD + '&variant=two')),
    )
    async with engine.connect() as db:
        merged = (
            await db.execute(sa.select(ResourceURL.id).where(ResourceURL.canonical_id.is_not(None)))
        ).scalars().all()
    assert merged

    async with engine.begin() as db:
        await db.execute(sa.update(ResourceURL).values(last_checked_at=dt.datetime(2000, 1, 1)))

    historical = SimpleNamespace(closed=False, call_action=AsyncMock(side_effect=renewed))
    historical.image_urls = OneBotImageURLs(historical)
    payload = chain(OLD + '&variant=two')
    await asyncio.wait_for(refresh_images(engine, historical, payload), 10)
    assert payload[1]['url'] == NEW
