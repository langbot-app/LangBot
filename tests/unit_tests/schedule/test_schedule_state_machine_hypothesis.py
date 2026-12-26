"""Calendar and stale-slot properties at the scheduler repository boundary."""

import asyncio
import calendar
import datetime as dt
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from hypothesis import example, given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
from sqlalchemy.ext.asyncio import create_async_engine

from langbot_plugin.api.entities.builtin.provider.message import MessageChunk
from langbot.pkg.platform.schedule_conversation import _final_text
from langbot.pkg.api.http.service.schedule_reminder import ReminderScope, ReminderService
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.engine import SchedulerEngine
from langbot.pkg.schedule.parser import parse_schedule
from langbot.pkg.schedule.reminders import reminder_schedule
from langbot.pkg.schedule.spi import ScheduledExecutionResult

from tests.unit_tests.schedule.test_engine_integration import WORKSPACE, _repository, _task


zones = st.sampled_from(['UTC', 'Pacific/Kiritimati', 'America/New_York', 'Asia/Kathmandu'])
years = st.integers(2000, 2035)


@given(years, st.integers(1, 12), zones, st.sampled_from([0, 23]))
@example(2024, 2, 'Pacific/Kiritimati', 0)
@example(2023, 2, 'America/New_York', 23)
def test_month_end_cron_and_one_shot_reminder(year, month, zone, hour):
    day = calendar.monthrange(year, month)[1]
    wall = dt.datetime(year, month, day, hour, 59)
    instant = wall.replace(tzinfo=ZoneInfo(zone)).astimezone(dt.UTC)
    clock = FakeClock(instant - dt.timedelta(seconds=1))
    fields = reminder_schedule(
        at=wall.isoformat(),
        after=None,
        cron=None,
        every_minutes=None,
        timezone_name=zone,
        now=clock.utc_now().replace(tzinfo=dt.UTC),
    )
    once = parse_schedule(fields)
    cron = parse_schedule('cron', timezone=zone, cron_expression=f'59 {hour} {day} {month} *')
    expected = instant.replace(tzinfo=None)
    assert once.next_run(clock.utc_now()) == cron.next_run(clock.utc_now()) == expected
    clock.advance(1)
    assert once.next_run(clock.utc_now()) is None
    next_year = year + 1
    while calendar.monthrange(next_year, month)[1] < day:
        next_year += 1
    next_wall = wall.replace(year=next_year, tzinfo=ZoneInfo(zone))
    assert cron.next_run(clock.utc_now()) == next_wall.astimezone(dt.UTC).replace(tzinfo=None)


@given(st.integers(0, 4), st.sampled_from(['*/0', '?', '2-1', '1,', '90']))
def test_invalid_cron_field_rejected(field, invalid):
    fields = ['*'] * 5
    fields[field] = invalid
    with pytest.raises(ValueError):
        parse_schedule('cron', cron_expression=' '.join(fields))


@given(st.integers(1, 6), st.dates(min_value=dt.date(2010, 1, 1), max_value=dt.date(2040, 12, 31)))
def test_numeric_weekday_range_ending_on_sunday(first, date):
    cursor = dt.datetime.combine(date, dt.time())
    spec = parse_schedule('cron', cron_expression=f'0 0 * * {first}-7')
    for _ in range(8):
        expected = cursor + dt.timedelta(days=1)
        while expected.isoweekday() < first:
            expected += dt.timedelta(days=1)
        assert spec.next_run(cursor) == expected
        cursor = expected


@given(
    st.lists(st.sampled_from(['pause', 'resume']), max_size=4),
    st.sampled_from(['tick', 'delete', 'cancel']),
    st.integers(2, 4),
)
@example([], 'tick', 4)
@example(['pause'], 'tick', 2)
@example(['pause', 'resume'], 'tick', 3)
@scaled_settings(max_examples=18, deadline=None)
async def test_competing_dispatchers_recheck_a_slot_after_edits(edits, final, count):
    clock = FakeClock(dt.datetime(2024, 2, 29, 23, 59))
    due = clock.utc_now()
    scope = ReminderScope('ws', 'bot', 'person', 'user', 'user', False)
    calls = []
    arrived = asyncio.Event()
    release = asyncio.Event()
    waiting = 0

    async def admission(_workspace):
        nonlocal waiting
        waiting += 1
        if waiting == count:
            arrived.set()
        await release.wait()
        return True

    def fire(context):
        calls.append(context.scheduled_for)
        return ScheduledExecutionResult.success()

    with TemporaryDirectory() as directory:
        engine = create_async_engine(f'sqlite+aiosqlite:///{Path(directory) / "race.db"}')
        repo = SchedulerRepository(engine)
        reminders = ReminderService(SimpleNamespace(schedule_service=SimpleNamespace(repository=repo)))
        schedulers = [SchedulerEngine(repo, clock=clock, admission_checker=admission) for _ in range(count)]
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.execute(sa.insert(Workspace).values(uuid='ws', instance_uuid='i', name='W', slug='w'))
            for scheduler in schedulers:
                scheduler.registry.register('test', fire)
            task = await repo.create_task(
                'ws',
                name='test',
                schedule_type='interval',
                interval_seconds=300,
                action_type='test',
                next_run_at=due,
                owner_type='conversation',
                owner_ref=scope.owner_ref,
            )
            clock.advance(1)
            workers = [worker for scheduler in schedulers for worker in await scheduler.tick_once()]
            await asyncio.wait_for(arrived.wait(), 5)
            active = True
            for edit in edits:
                if edit == 'pause' and active:
                    assert await reminders.set_paused(scope, True) == 1
                    active = False
                elif edit == 'resume' and not active:
                    await repo.resume_task('ws', task.uuid, next_run_at=due)
                    active = True
            if final == 'delete':
                assert await repo.delete_task('ws', task.uuid)
                active = False
            elif final == 'cancel':
                assert await reminders.cancel(scope, task.uuid) == 1
                active = False
            release.set()
            await asyncio.gather(*workers)
            assert calls == ([due] if active and 'pause' not in edits else [])
            for _ in range(2):
                clock.advance(1)
                workers = [worker for scheduler in schedulers for worker in await scheduler.tick_once()]
                await asyncio.gather(*workers)
            assert calls == ([due] if active else [])
            runs = await repo.list_runs('ws', task.uuid)
            assert [(r.scheduled_for, r.status) for r in runs] == [(slot, 'completed') for slot in calls]
        finally:
            release.set()
            for scheduler in schedulers:
                await scheduler.shutdown()
            await engine.dispose()


@pytest.mark.parametrize('cancel_queued', [False, True], ids=['executing', 'waiting-for-slot'])
async def test_paused_task_with_cancelled_claim_stops_delivery(cancel_queued):
    engine, repo = await _repository()
    clock = FakeClock(dt.datetime(2026, 1, 1, 9))
    scheduler = SchedulerEngine(repo, clock=clock, max_concurrent_executions=1)
    release, entered, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    delivered = []

    async def deliver(context):
        entered.set()
        await release.wait()
        delivered.append(context.run_uuid)
        return ScheduledExecutionResult.success()

    scheduler.registry.register('test', deliver)
    try:
        task = await _task(repo)
        runs = [await repo.trigger_task(WORKSPACE, task.uuid) for _ in range(2)]
        first = scheduler.start_run(runs[0], task)
        await asyncio.wait_for(entered.wait(), 5)

        async def execute_second():
            queued.set()
            return await scheduler.execute_run(runs[1], task)

        async with asyncio.TaskGroup() as group:
            second = group.create_task(execute_second())
            await asyncio.wait_for(queued.wait(), 5)
            victim = int(cancel_queued)
            await repo.pause_task(WORKSPACE, task.uuid)
            row = await repo.cancel_run(WORKSPACE, task.uuid, runs[victim].uuid)
            assert row.status == 'cancelled'
            assert scheduler.cancel_run(row.uuid)
            release.set()
            first_result = await asyncio.wait_for(first, 5)
        results = [first_result, second.result()]
        assert [results[victim].status, results[1 - victim].status] == ['cancelled', 'completed']
        clock.advance(86400)
        await scheduler.load_horizon()
        await asyncio.gather(*await scheduler.tick_once())
        assert delivered == [runs[1 - victim].uuid]
    finally:
        release.set()
        await scheduler.shutdown()
        await engine.dispose()


@given(st.lists(st.text(min_size=1, max_size=12), min_size=2, max_size=8))
def test_stream_partition_does_not_change_scheduled_answer(parts):
    chunks = [MessageChunk(role='assistant', content=part) for part in parts]
    assert _final_text(chunks) == ''
    answer = ''.join(parts)
    chunks[-1].is_final = True
    chunks[-1].all_content = answer
    assert _final_text(chunks) == answer
