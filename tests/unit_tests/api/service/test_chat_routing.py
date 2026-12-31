"""A Chat must never disappear below a committed message route."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.api.http.service.pipeline import PipelineService
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.persistence.mgr import PersistenceManager


WORKSPACE = 'shop'
ORIGINAL = {'id': 'private', 'event_pattern': 'message.received', 'target_type': 'discard', 'target_uuid': ''}
TARGET = dict(ORIGINAL, target_type='pipeline', target_uuid='chat')


@pytest.fixture
async def services(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "routing.db"}')
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Bot.__table__.create)
            await conn.run_sync(LegacyPipeline.__table__.create)
            await conn.execute(
                sa.insert(LegacyPipeline).values(
                    workspace_uuid=WORKSPACE,
                    uuid='chat',
                    name='Help',
                    description='',
                    for_version='4.11',
                    stages=[],
                    config={},
                    is_default=True,
                )
            )
            await conn.execute(
                sa.insert(Bot).values(
                    workspace_uuid=WORKSPACE,
                    uuid='bot',
                    name='Shop',
                    description='',
                    adapter='web',
                    adapter_config={},
                    event_bindings=[ORIGINAL],
                )
            )
        ap = SimpleNamespace(
            instance_config=SimpleNamespace(data={}),
            platform_mgr=SimpleNamespace(remove_bot=AsyncMock()),
            pipeline_mgr=SimpleNamespace(remove_pipeline=AsyncMock()),
            sess_mgr=SimpleNamespace(session_list=[]),
        )
        ap.persistence_mgr = PersistenceManager(ap)
        ap.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
        ap.bot_service = BotService(ap)
        ap.pipeline_service = PipelineService(ap)
        yield ap
    finally:
        await engine.dispose()


async def _assign(bots, action):
    if action == 'rebind':
        return await bots.bind_event_route(WORKSPACE, 'bot', ORIGINAL, 'pipeline', 'chat')
    if action == 'update':
        return await bots.update_bot(WORKSPACE, 'bot', {'event_bindings': [TARGET]})
    bot = {'name': 'New', 'adapter': 'web', 'adapter_config': {}}
    if action == 'create':
        bot['event_bindings'] = [TARGET]
    return await bots.create_bot(WORKSPACE, bot)


@pytest.mark.parametrize('action', ['create', 'default', 'update', 'rebind'])
async def test_delete_wins_between_route_validation_and_publication(services, monkeypatch, action):
    bots = services.bot_service
    pipeline = services.pipeline_service
    # Stop an already validated write until the delete has seen the old bindings.
    validated = asyncio.Event()
    checked = asyncio.Event()
    method = '_build_default_event_bindings' if action == 'default' else '_normalize_event_bindings'
    prepare = getattr(bots, method)
    guard = bots.require_processor_unbound

    async def pause(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        validated.set()
        await checked.wait()
        return result

    async def observe(*args):
        await guard(*args)
        checked.set()

    monkeypatch.setattr(bots, method, pause)
    monkeypatch.setattr(bots, 'require_processor_unbound', observe)

    async def rejected():
        with pytest.raises(ValueError, match='Pipeline not found'):
            await _assign(bots, action)

    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        group.create_task(rejected())
        await validated.wait()
        await pipeline.delete_pipeline(WORKSPACE, 'chat')
    assert await pipeline.get_pipeline(WORKSPACE, 'chat') is None
    assert [b['event_bindings'] for b in await bots.get_bots(WORKSPACE)] == [[ORIGINAL]]
    services.platform_mgr.remove_bot.assert_not_awaited()


@pytest.mark.parametrize('action', ['create', 'default', 'update', 'rebind'])
async def test_published_binding_blocks_retirement(services, action):
    await _assign(services.bot_service, action)
    with pytest.raises(ApplicationAPIException) as error:
        await services.pipeline_service.delete_pipeline(WORKSPACE, 'chat')
    assert error.value.error.code == 'resource_in_use'
    assert error.value.error.status_code == 409
    services.pipeline_mgr.remove_pipeline.assert_not_awaited()
    assert await services.pipeline_service.get_pipeline(WORKSPACE, 'chat') is not None
