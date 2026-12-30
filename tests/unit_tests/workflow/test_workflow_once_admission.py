"""Reject a newly elapsed start without publishing any part of the workflow edit."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.service.workflow import WorkflowService
from langbot.pkg.entity.persistence.workflow import WorkflowVersion
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from tests.unit_tests.schedule.test_schedule_hardening_lang746 import WORKSPACE, _repository


def _graph(at, hour):
    # Put the valid recurring start first to expose partial schedule writes.
    return {
        'nodes': [
            {
                'type': 'start',
                'id': key,
                'config': {
                    'type': 'schedule',
                    'bot_uuid': 'reports',
                    'targets': [{'type': 'person', 'id': key}],
                    **spec,
                },
            }
            for key, spec in [('daily', {'cron': f'0 {hour} * * *'}), ('launch', {'run_at': at})]
        ],
        'edges': [],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['create', 'edit', 'timezone'])
async def test_invalid_once_cannot_leave_a_definition_version_or_sibling_schedule(change):
    engine, _ = await _repository()
    persistence = PersistenceManager(SimpleNamespace())
    persistence.db = SimpleNamespace(get_engine=lambda: engine)
    repository = SchedulerRepository(persistence)
    service = WorkflowService(
        SimpleNamespace(
            persistence_mgr=persistence,
            instance_config=SimpleNamespace(data={}),
            scheduler_mgr=SimpleNamespace(repository=repository),
        )
    )

    async def snapshot():
        tasks = await repository.list_tasks(WORKSPACE, include_archived=True)
        async with engine.connect() as conn:
            versions = (await conn.execute(sa.select(WorkflowVersion).order_by(WorkflowVersion.version))).all()
        return (
            await service.get_workflows(WORKSPACE),
            await service.get_workflow(WORKSPACE, key) if key else None,
            versions,
            sorted((t.uuid, t.schedule_version, t.next_run_at, t.cron_expression) for t in tasks),
        )

    try:
        key = None
        if change != 'create':
            soon = (datetime.now(timezone.utc) + timedelta(hours=4)).strftime('%Y-%m-%dT%H:%M')
            key = await service.create_workflow(WORKSPACE, {'graph': _graph(soon, 8), 'timezone': 'UTC'})
        before = await snapshot()
        invalid = {'graph': _graph('2020-04-01T09:30', 11)}
        with pytest.raises(ValueError, match='once run_at must be in the future'):
            if change == 'create':
                await service.create_workflow(WORKSPACE, invalid)
            elif change == 'timezone':
                # The same wall clock is eight hours earlier in UTC.
                await service.update_workflow(WORKSPACE, key, {'timezone': 'Asia/Shanghai'})
            else:
                await service.update_workflow(WORKSPACE, key, invalid)
        assert await snapshot() == before
    finally:
        await engine.dispose()
