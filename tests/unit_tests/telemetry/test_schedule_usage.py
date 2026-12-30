"""Scheduled task telemetry: what is counted, and that nothing of the user's is in it (LANG-974)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.service import schedule_usage
from langbot.pkg.api.http.service.schedule import ScheduleService
from langbot.pkg.entity.persistence import agent_run, monitoring, user  # noqa: F401
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence import heartbeat
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.engine import SchedulerEngine
from langbot.pkg.schedule.spi import ErrorBucket, ExecutorRegistry, ScheduledExecutionResult
from langbot.pkg.telemetry import usage

from tests.unit_tests.schedule.test_reminders import _tool, env  # noqa: F401

pytestmark = pytest.mark.asyncio
WORKSPACE = '00000000-0000-0000-0000-00000000000a'
SECRET = 'Send the Q4 numbers to alice@example.com'


@pytest.fixture(autouse=True)
def reset_usage():
    usage._workspaces.clear()
    heartbeat._agent_count_cache.clear()
    yield
    usage._workspaces.clear()
    heartbeat._agent_count_cache.clear()


def counted(workspace=WORKSPACE):
    batch = usage.take_batch(workspace)
    return {(metric, *dims.values()): count for metric, dims, count in (batch or {'c': []})['c']}


def app(**values):
    return SimpleNamespace(instance_config=SimpleNamespace(data={}), **values)


@pytest.fixture
async def repository():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(
            sa.insert(Workspace).values(uuid=WORKSPACE, instance_uuid='instance', name='Workspace', slug='workspace')
        )
    yield SchedulerRepository(engine)
    await engine.dispose()


async def _task(repository, **values):
    return await repository.create_task(
        WORKSPACE,
        **{
            'name': SECRET,
            'schedule_type': 'cron',
            'cron_expression': '0 9 * * *',
            'timezone': 'UTC',
            'action_type': 'agent',
            'action_spec_json': {'type': 'agent', 'agent_uuid': 'agent', 'prompt_template': SECRET},
            'next_run_at': dt.datetime(2026, 1, 1, 9),
            'concurrency_policy': 'allow',
            'owner_type': 'user',
            **values,
        },
    )


async def _claim(repository, task, now):
    return await repository.claim_due(
        WORKSPACE, task.uuid, task.schedule_version, task.next_run_at, now=now, next_run_at=dt.datetime(2026, 1, 2, 9)
    )


async def test_finished_runs_count_action_owner_trigger_outcome_and_buckets(repository):
    registry = ExecutorRegistry()
    results = iter(
        [
            ScheduledExecutionResult.success(SECRET),
            ScheduledExecutionResult(status='cancelled', status_reason='runner_cancelled'),
            ScheduledExecutionResult.failure(ErrorBucket.PERMANENT_INVALID, reason='agent_not_found'),
            ScheduledExecutionResult.failure(ErrorBucket.PERMISSION_DENIED, reason='task_files_unavailable'),
            ScheduledExecutionResult.failure(ErrorBucket.PERMANENT_INVALID, reason=SECRET),
        ]
    )
    registry.register('agent', lambda context: next(results))
    clock = FakeClock(dt.datetime(2026, 1, 1, 9, 0, 30))
    scheduler = SchedulerEngine(
        repository, clock=clock, registry=registry, run_observer=schedule_usage.run_observer(app())
    )
    for _ in range(5):
        task = await _task(repository)
        await scheduler.execute_run(await _claim(repository, task, clock.utc_now()), task)

    counts = counted()
    assert counts[('schedule.run', 'agent', 'user', 'schedule', 'ok', '')] == 1
    assert counts[('schedule.run', 'agent', 'user', 'schedule', 'cancelled', 'runner_cancelled')] == 1
    assert counts[('schedule.run', 'agent', 'user', 'schedule', 'failed', 'agent_not_found')] == 1
    assert counts[('schedule.run', 'agent', 'user', 'schedule', 'failed', 'task_files_unavailable')] == 1
    # A reason that is not one of LangBot's codes never leaves.
    assert counts[('schedule.run', 'agent', 'user', 'schedule', 'failed', 'other')] == 1
    # Started 30 s after it was due.
    assert counts[('schedule.size', 'agent', '<1s', '<60s')] == 5
    assert 'alice' not in json.dumps(usage.take_batch(WORKSPACE))


async def test_misfires_and_claim_time_skips_are_counted_without_running(repository):
    calls = []
    registry = ExecutorRegistry()
    registry.register('agent', lambda context: calls.append(context) or ScheduledExecutionResult.success())
    clock = FakeClock(dt.datetime(2026, 1, 1, 9, 5))
    scheduler = SchedulerEngine(
        repository, clock=clock, registry=registry, run_observer=schedule_usage.run_observer(app())
    )
    task = await _task(repository, action_type='workflow', owner_type='workflow')
    await scheduler.on_task_changed(task)
    clock.advance(1)
    await asyncio.gather(*await scheduler.tick_once())

    assert calls == []
    assert counted() == {('schedule.run', 'workflow', 'workflow', 'schedule', 'misfired', 'misfire_grace_exceeded'): 1}


async def test_skipped_retry_preserves_the_claim_reason():
    observe = schedule_usage.run_observer(app())
    task = SimpleNamespace(action_type='agent', owner_type='user')
    run = SimpleNamespace(workspace_uuid=WORKSPACE, trigger_source='retry')
    observe(task, run, 'skipped', 'claim_not_running')

    assert counted() == {('schedule.run', 'agent', 'user', 'retry', 'skipped', 'claim_not_running'): 1}


async def test_circuit_opening_and_retries_are_counted():
    class Repository:
        async def complete_run(self, *_args, **_kwargs):
            return SimpleNamespace(circuit_opened=True)

    scheduler = SchedulerEngine(Repository(), run_observer=schedule_usage.run_observer(app()))
    run = SimpleNamespace(uuid='run', workspace_uuid=WORKSPACE, trigger_source='retry')
    task = SimpleNamespace(action_type='box_script', owner_type='plugin')
    result = ScheduledExecutionResult.failure(ErrorBucket.TEMPORARY_UNAVAILABLE, reason='timeout')
    await scheduler._complete(WORKSPACE, run, result, task=task, seconds=12)

    assert counted() == {
        ('schedule.run', 'box_script', 'plugin', 'retry', 'failed', 'timeout'): 1,
        # Retries and manual runs have no lateness.
        ('schedule.size', 'box_script', '<60s', ''): 1,
        ('schedule.circuit', 'box_script'): 1,
    }


async def test_observer_failures_never_reach_the_run(repository):
    def broken(*_args, **_kwargs):
        raise RuntimeError('boom')

    registry = ExecutorRegistry()
    registry.register('agent', lambda context: ScheduledExecutionResult.success())
    clock = FakeClock(dt.datetime(2026, 1, 1, 9))
    scheduler = SchedulerEngine(repository, clock=clock, registry=registry, run_observer=broken)
    task = await _task(repository)
    result = await scheduler.execute_run(await _claim(repository, task, clock.utc_now()), task)
    assert result.status == 'completed'


async def test_task_changes_count_operation_action_cadence_and_caller(repository):
    service = ScheduleService(app(scheduler_mgr=SimpleNamespace(repository=repository)), repository=repository)
    member = RequestContext(
        instance_uuid='instance',
        placement_generation=1,
        request_id='request',
        auth_type='user_token',
        principal=PrincipalContext(principal_type=PrincipalType.ACCOUNT, account_uuid='member'),
        workspace=WorkspaceContext(
            workspace_uuid=WORKSPACE, membership_uuid='m', role='owner', permissions=frozenset()
        ),
    )
    created = await service.create(
        member,
        {
            'name': SECRET,
            'schedule_type': 'interval',
            'interval_seconds': 3600,
            'action_spec': {'type': 'agent', 'agent_uuid': 'agent', 'prompt_template': SECRET},
        },
    )
    await service.pause(member, created['uuid'])
    await service.resume(member, created['uuid'])
    await service.update(member, created['uuid'], {'name': 'renamed'})
    await service.delete(member, created['uuid'])

    assert counted() == {
        ('schedule.manage', op, 'agent', 'interval', 'webui'): 1
        for op in ('create', 'pause', 'resume', 'update', 'delete')
    }


def test_callers():
    def principal(kind, **values):
        return SimpleNamespace(principal=SimpleNamespace(principal_type=kind, **values))

    assert schedule_usage.by(principal(PrincipalType.API_KEY)) == 'api'
    assert schedule_usage.by(principal(PrincipalType.PLUGIN, run_id=None)) == 'plugin'
    assert schedule_usage.by(principal(PrincipalType.PLUGIN, run_id='run')) == 'agent'
    assert schedule_usage.by(principal(PrincipalType.PROCESSOR)) == 'agent'
    assert schedule_usage.by(WORKSPACE) == 'other'
    token = usage.actor.set('assistant')
    try:
        assert schedule_usage.by(principal(PrincipalType.ACCOUNT)) == 'assistant'
    finally:
        usage.actor.reset(token)


async def test_chat_reminders_count_apart_from_configured_tasks(env):  # noqa: F811
    ap, repository = env
    created = await _tool(ap, 'reminder_create', {'instruction': SECRET, 'after': 'PT5M'})
    await _tool(ap, 'reminder_cancel', {'reminder_id': created['reminder']['id']})

    counts = counted()
    assert counts == {
        ('schedule.reminder', 'create', 'once', 'agent'): 1,
        ('schedule.reminder', 'cancel', '', 'agent'): 1,
    }


async def test_heartbeat_counts_configured_active_and_reminder_tasks(repository):
    await _task(repository)
    await _task(repository, owner_key='paused', manual_paused=True)
    await _task(repository, owner_key='gone', status='archived')
    await _task(repository, owner_type='conversation', owner_ref='bot:person_u1', action_type='conversation')

    engine = repository.engine

    async def execute_async(statement):
        async with engine.connect() as connection:
            return await connection.execute(statement)

    ap = app(persistence_mgr=SimpleNamespace(execute_async=execute_async))
    assert await heartbeat._workspace_schedule_counts(ap.persistence_mgr, WORKSPACE) == {
        'schedule': 2,
        'schedule_active': 1,
        'schedule_reminder': 1,
    }


def test_every_reason_code_the_scheduler_sets_is_reported():
    """A reason code missing from SCHEDULE_REASONS would silently become 'other'."""
    import pathlib
    import re

    root = pathlib.Path(usage.__file__).parents[1]
    files = [
        root / 'schedule' / 'engine.py',
        root / 'persistence' / 'repositories' / 'schedule.py',
        *root.glob('*/schedule_*.py'),
    ]
    pattern = re.compile(
        r"(?:reason=|await self._insert_skipped\([^)]*?|_Skip\(|ScheduleDeliveryError\([^,]+,\s*)'([a-z][a-z0-9_]+)'",
        re.S,
    )
    found = {code for path in files for code in pattern.findall(path.read_text())}
    assert {'bot_not_found', 'misfire_grace_exceeded', 'timeout'} <= found
    assert found - set(usage.SCHEDULE_REASONS) == set()
