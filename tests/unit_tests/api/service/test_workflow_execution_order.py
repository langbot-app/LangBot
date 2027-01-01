"""The execution list is consumed one offset page at a time by the workflow UI."""

from datetime import datetime
from types import SimpleNamespace

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.service.workflow import WorkflowService
from langbot.pkg.entity.persistence.workflow import WorkflowExecution
from langbot.pkg.persistence.mgr import PersistenceManager


async def test_execution_page_order_is_deterministic():
    engine = create_async_engine('sqlite+aiosqlite://')
    app = SimpleNamespace()
    app.persistence_mgr = PersistenceManager(app)
    app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    service = WorkflowService(app)

    def run(key, minute, *, status='completed', workspace='studio', workflow='weekly'):
        return dict(
            uuid=key,
            workspace_uuid=workspace,
            workflow_uuid=workflow,
            trigger='manual',
            session_id='s',
            input_text=key,
            status=status,
            started_at=datetime(2026, 1, 1, 12, minute),
        )

    # The equal-time batch crosses a page boundary. Neither insertion order nor
    # UUID order alone is the order in which the history should be displayed.
    try:
        async with engine.begin() as connection:
            await connection.run_sync(WorkflowExecution.__table__.create)
            await connection.execute(
                sa.insert(WorkflowExecution),
                [
                    run('b', 1, status='failed'),
                    run('z', 0),
                    run('a', 1),
                    run('c', 1),
                    run('0', 2, status='failed'),
                    run('foreign', 3, workspace='other'),
                    run('another', 4, workflow='daily'),
                ],
            )

        for status, expected in [(None, ['0', 'c', 'b', 'a', 'z']), ('failed', ['0', 'b'])]:
            for offset in range(0, len(expected) + 2, 2):
                page = await service.get_executions('studio', 'weekly', limit=2, offset=offset, status=status)
                assert page['total'] == len(expected)
                keys = [item['uuid'] for item in page['executions']]
                assert keys == expected[offset : offset + 2]
    finally:
        await engine.dispose()
