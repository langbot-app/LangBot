"""Queue ownership, placement revalidation and Cloud database lifetime."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.persistence.tenant_uow import PersistenceScope
from unit_tests.pipeline.scheduling import SCOPE, consuming, enqueue, make_app


async def test_moved_workspace_and_replacement_instance_do_not_receive_old_queued_turns():
    app = make_app()
    for placement in (replace(SCOPE, placement_generation=2), replace(SCOPE, instance_uuid='moved')):
        old = await enqueue(app, 'queued before move')
        app.placement = placement
        async with consuming(app):
            await old._completion_event.wait()
            assert not app.delivered
            assert await app.query_pool.get_query('workspace', old.query_uuid) is None
    app.placement = SCOPE
    async with consuming(app):
        # A consumer started on an empty queue must still wake up for new work.
        await asyncio.sleep(0)
        current = await enqueue(app, 'active')
        await current._completion_event.wait()
        assert app.delivered == [current]
        assert await app.query_pool.get_query_by_legacy_id('workspace', current.query_id) is None


async def test_cloud_controller_releases_database_connection_during_pipeline_wait(tmp_path):
    app = make_app()
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "pipeline-short-scope.db"}')
    db = PersistenceManager(app, mode=PersistenceMode.CLOUD_RUNTIME)
    db.db = SimpleNamespace(get_engine=lambda: engine)
    app.persistence_mgr = db
    waiting, release = asyncio.Event(), asyncio.Event()
    checked_out = set()

    @sa.event.listens_for(engine.sync_engine, 'checkout')
    def checkout(_conn, record, _proxy):
        checked_out.add(record)

    @sa.event.listens_for(engine.sync_engine, 'checkin')
    def checkin(_conn, record):
        checked_out.remove(record)

    async def read():
        assert db.current_scope() == PersistenceScope.workspace('workspace')
        assert db.current_session() is None
        await db.execute_async(sa.select(sa.literal(1)))
        assert db.current_session() is None

    async def binding(workspace, *, expected_generation):
        await read()
        return SCOPE

    async def lookup(context, pipeline_uuid):
        await read()
        return app.pipeline

    async def run(query):
        await read()
        waiting.set()
        await release.wait()
        await read()
        app.delivered.append(query)

    app.workspace_service.get_execution_binding = binding
    app.pipeline_mgr.get_pipeline_by_uuid = lookup
    app.pipeline.run = run
    try:
        query = await enqueue(app)
        async with consuming(app):
            await waiting.wait()
            assert not checked_out
            assert not app.query_pool.queries
            assert await app.query_pool.get_query('workspace', query.query_uuid) is query
            release.set()
            await query._completion_event.wait()
            assert not checked_out
            assert app.delivered == [query]
            assert await app.query_pool.get_query('workspace', query.query_uuid) is None
    finally:
        await engine.dispose()
