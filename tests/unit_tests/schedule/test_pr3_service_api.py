from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.service.schedule import ScheduleService
from langbot.pkg.entity.persistence import agent_run, monitoring, user  # noqa: F401
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.schedule import ScheduledWorkspaceCounter
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository


pytestmark = pytest.mark.asyncio
WORKSPACE = '00000000-0000-0000-0000-00000000000a'


def _agent_action():
    return {'type': 'agent', 'agent_uuid': 'agent', 'prompt_template': 'hello'}


async def _service():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(
            sa.insert(Workspace).values(uuid=WORKSPACE, instance_uuid='instance', name='Workspace', slug='workspace')
        )
    repository = SchedulerRepository(engine)
    executed = []

    async def execute(run, task):
        executed.append(run.uuid)
        return SimpleNamespace(status='completed')

    app = SimpleNamespace(
        persistence_mgr=engine,
        instance_config=SimpleNamespace(data={}),
        deployment=SimpleNamespace(mode='local'),
        scheduler_mgr=SimpleNamespace(repository=repository, execute_run=execute),
    )
    return engine, repository, ScheduleService(app), executed


async def test_resume_recomputes_recurring_next_run_and_rejects_expired_once():
    engine, repository, service, _ = await _service()
    try:
        cron = await service.create(
            WORKSPACE,
            {
                'name': 'cron',
                'schedule_type': 'cron',
                'cron_expression': '*/5 * * * *',
                'action_spec': _agent_action(),
            },
        )
        await service.pause(WORKSPACE, cron['uuid'])
        resumed = await service.resume(WORKSPACE, cron['uuid'])
        assert resumed['next_run_at'] is not None
        assert dt.datetime.fromisoformat(resumed['next_run_at']) > dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)

        interval = await service.create(
            WORKSPACE,
            {
                'name': 'interval',
                'schedule_type': 'interval',
                'interval_seconds': 60,
                'action_spec': _agent_action(),
            },
        )
        await service.pause(WORKSPACE, interval['uuid'])
        resumed_interval = await service.resume(WORKSPACE, interval['uuid'])
        assert resumed_interval['next_run_at'] is not None

        once = await repository.create_task(
            WORKSPACE,
            name='expired once',
            schedule_type='once',
            run_at=dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=1),
            next_run_at=None,
            action_type='agent',
            action_spec_json=_agent_action(),
        )
        await repository.pause_task(WORKSPACE, once.uuid)
        with pytest.raises(ValueError, match='expired once'):
            await service.resume(WORKSPACE, once.uuid)

        replacement = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
        resumed_once = await service.resume(WORKSPACE, once.uuid, replacement)
        assert resumed_once['run_at'] == replacement.replace(tzinfo=None).isoformat()
        assert resumed_once['next_run_at'] == replacement.replace(tzinfo=None).isoformat()
    finally:
        await engine.dispose()


async def test_trigger_skipped_does_not_execute_and_runs_include_targets():
    engine, repository, service, executed = await _service()
    try:
        task = await service.create(
            WORKSPACE,
            {
                'name': 'trigger',
                'schedule_type': 'interval',
                'interval_seconds': 60,
                'action_spec': _agent_action(),
            },
        )
        async with engine.begin() as connection:
            await connection.execute(
                sa.insert(ScheduledWorkspaceCounter).values(workspace_uuid=WORKSPACE, running_count=5)
            )
            await connection.execute(
                sa.update(ScheduledWorkspaceCounter)
                .where(ScheduledWorkspaceCounter.workspace_uuid == WORKSPACE)
                .values(running_count=5)
            )
        skipped = await service.trigger(WORKSPACE, task['uuid'])
        assert skipped['status'] == 'skipped'
        assert executed == []

        await repository.record_target(
            WORKSPACE,
            skipped['uuid'],
            0,
            target_type='group',
            target_id='group-1',
            status='skipped',
        )
        runs = await service.runs(WORKSPACE, task['uuid'])
        assert runs[0]['targets'][0]['target_id'] == 'group-1'

        archived = await service.archive(WORKSPACE, task['uuid'])
        assert archived['archive_reason'] == 'user_archived'
    finally:
        await engine.dispose()


async def test_trigger_returns_terminal_status_after_executor_and_serializes_run_times():
    run = {'uuid': 'run', 'status': 'running', 'scheduled_for': dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)}
    task = {'uuid': 'task', 'status': 'active', 'enabled': True}

    class Repository:
        async def get_task(self, workspace_uuid, schedule_uuid):
            return task

        async def trigger_task(self, workspace_uuid, schedule_uuid, *, occurrence_key):
            return run

        async def get_run(self, workspace_uuid, schedule_uuid, run_uuid):
            return run

    async def execute(_run, _task):
        return SimpleNamespace(status='completed')

    app = SimpleNamespace(
        scheduler_mgr=SimpleNamespace(repository=Repository(), execute_run=execute),
        persistence_mgr=None,
    )
    service = ScheduleService(app, repository=app.scheduler_mgr.repository)

    result = await service.trigger(WORKSPACE, 'task')

    assert result['status'] == 'completed'
    assert isinstance(result['scheduled_for'], str)


async def test_agent_schedule_origin_is_pinned_by_the_service_and_cannot_be_promoted():
    from langbot.pkg.api.context import PrincipalType, PrincipalContext, RequestContext, WorkspaceContext

    def caller(kind, **values):
        return RequestContext(
            'instance',
            1,
            'call',
            'test',
            PrincipalContext(kind, **values),
            WorkspaceContext(WORKSPACE, 'm', 'owner', frozenset()),
        )

    engine, repository, service, _ = await _service()
    try:
        member = caller(PrincipalType.ACCOUNT, account_uuid='account')
        plugin = caller(PrincipalType.PLUGIN, installation_uuid='plugin')
        api = caller(PrincipalType.API_KEY, api_key_uuid='key')
        request = {'name': 'work', 'schedule_type': 'interval', 'interval_seconds': 600, 'action_spec': _agent_action()}
        for invalid in (
            dict(request, created_by='schedule:member:account'),
            dict(request, action_spec=dict(_agent_action(), instruction_author='member')),
        ):
            with pytest.raises(ValueError):
                await service.create_schedule(plugin, invalid)
        for action in (
            _agent_action(),
            {'type': 'workflow', 'workflow_uuid': 'wf', 'input_text': 'start'},
        ):
            scoped = dict(request, action_spec=dict(action, sandbox_scope='task:123'))
            for caller_context in (member, api, WORKSPACE):
                with pytest.raises(PermissionError):
                    await service.create_schedule(caller_context, scoped)
            created = await service.create_schedule(plugin, scoped)
            key = created['uuid']
            assert (await repository.get_task(WORKSPACE, key)).created_by == 'schedule:plugin:plugin'
            with pytest.raises(PermissionError):
                await service.update_schedule(member, key, {'action_spec': scoped['action_spec']})
            await service.update_schedule(member, key, {'name': 'edited'})
            assert (await repository.get_task(WORKSPACE, key)).created_by is None
        for invalid_scope in ('', 'a/b', 'x' * 129, '{global}'):
            with pytest.raises(ValueError):
                await service.create_schedule(
                    plugin, dict(request, action_spec=dict(_agent_action(), sandbox_scope=invalid_scope))
                )
        for context, expected in [
            (member, 'schedule:member:account'),
            (plugin, 'schedule:plugin:plugin'),
            (api, None),
            (WORKSPACE, None),
        ]:
            created = await service.create_schedule(context, request)
            key = created['uuid']
            assert created.get('created_by') is None
            assert (await repository.get_task(WORKSPACE, key)).created_by == expected
            if context == member:
                with pytest.raises(PermissionError):
                    await service.trigger_schedule(plugin, key)
                await service.update_schedule(member, key, {'name': 'changed'})
                assert (await repository.get_task(WORKSPACE, key)).created_by == expected
                await service.update_schedule(
                    plugin, key, {'action_spec': dict(_agent_action(), prompt_template='replaced')}
                )
            else:
                await service.update_schedule(member, key, {'interval_seconds': 1200})
            assert (await repository.get_task(WORKSPACE, key)).created_by is None
    finally:
        await engine.dispose()
