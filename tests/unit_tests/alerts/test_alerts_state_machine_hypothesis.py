"""Two alert workers with independent caches sharing the same incident table."""

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from hypothesis import strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.alerts.service import AlertService
from langbot.pkg.entity.persistence.alert import AlertIncident, AlertSetting
from langbot.pkg.telemetry import usage
from tests.unit_tests.test_workspace_alerts import _Persistence


@asynccontextmanager
async def database():
    with TemporaryDirectory() as directory, patch.object(usage, '_workspaces', {}):
        engine = create_async_engine(f'sqlite+aiosqlite:///{Path(directory) / "alerts.db"}')
        try:
            async with engine.begin() as connection:
                for table in (AlertSetting.__table__, AlertIncident.__table__):
                    await connection.run_sync(table.create)
            services = []
            for _ in range(2):
                ap = SimpleNamespace(instance_config=SimpleNamespace(data={}), persistence_mgr=_Persistence(engine))
                service = AlertService(ap)
                service._queue = asyncio.Queue()
                services.append(service)
            for ws in ('east', 'west'):
                await services[0].update_settings(ws, {'enabled': True})
            yield services, engine
        finally:
            await engine.dispose()


async def signal(service, ws, subject, failure):
    if failure:
        service.observe_failure(ws, 'bot_offline', subject)
    else:
        service.observe_recovery(ws, 'bot_offline', subject)
    await service._handle_signal(service._queue.get_nowait())


async def check(services, engine, opened, firing):
    async with engine.connect() as conn:
        rows = (await conn.execute(sa.select(AlertIncident))).all()
    assert Counter((r.workspace_uuid, r.subject_id) for r in rows) == opened
    assert Counter((r.workspace_uuid, r.subject_id) for r in rows if r.state == 'firing') == Counter(firing)
    for r in rows:
        assert r.fingerprint == f'bot_offline:{r.subject_id}'
        assert (r.state == 'resolved') == (r.resolved_at is not None)
    for ws in ('east', 'west'):
        batch = usage.take_batch(ws)
        counts = {
            (dims['rule'], dims['event']): count for metric, dims, count in batch['c'] if metric == 'alert.incident'
        }
        history = [r for r in rows if r.workspace_uuid == ws]
        assert counts.get(('bot_offline', 'opened'), 0) == len(history)
        assert counts.get(('bot_offline', 'resolved'), 0) == sum(r.state == 'resolved' for r in history)
        visible = await services[0].list_incidents(ws, state='firing')
        assert {r['id'] for r in visible} == {r.id for r in history if r.state == 'firing'}


class IncidentLifecycle(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.runner = asyncio.Runner()
        self.db = database()
        self.services, self.engine = self.runner.run(self.db.__aenter__())
        self.opened = Counter()
        self.firing = set()

    @rule(
        ws=st.sampled_from(('east', 'west')),
        subject=st.sampled_from(('a', 'b')),
        replica=st.integers(0, 1),
        failure=st.booleans(),
    )
    def deliver(self, ws, subject, replica, failure):
        self.runner.run(signal(self.services[replica], ws, subject, failure))
        key = (ws, subject)
        if failure:
            if key not in self.firing:
                self.opened[key] += 1
            self.firing.add(key)
        else:
            self.firing.discard(key)

    @invariant()
    def history_matches(self):
        self.runner.run(check(self.services, self.engine, self.opened, self.firing))

    def teardown(self):
        try:
            self.runner.run(self.db.__aexit__(None, None, None))
        finally:
            self.runner.close()


TestIncidentLifecycle = IncidentLifecycle.TestCase
TestIncidentLifecycle.settings = scaled_settings(max_examples=25, stateful_step_count=16, deadline=None)


@pytest.mark.asyncio
async def test_recovery_on_another_worker_then_immediate_relapse():
    async with database() as (services, engine):
        key = ('east', 'a')
        other = ('west', 'a')
        await signal(services[0], *other, True)
        await signal(services[0], *key, True)
        await signal(services[1], *key, False)
        await check(services, engine, Counter({key: 1, other: 1}), {other})
        await signal(services[0], *key, True)
        await check(services, engine, Counter({key: 2, other: 1}), {key, other})


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [True, False])
async def test_duplicate_transitions_race_at_write(failure):
    async with database() as (services, engine):
        key = ('west', 'a')
        if not failure:
            await signal(services[0], *key, True)
        barrier = asyncio.Barrier(2)
        write_type = sa.sql.Insert if failure else sa.sql.Update

        def intercept(execute):
            async def before_write(ws, statement):
                if isinstance(statement, write_type):
                    await barrier.wait()
                return await execute(ws, statement)

            return before_write

        for service in services:
            service._execute = intercept(service._execute)
        async with asyncio.timeout(5):
            await asyncio.gather(*(signal(service, *key, failure) for service in services))
        await check(services, engine, Counter({key: 1}), {key} if failure else set())


@pytest.mark.asyncio
@pytest.mark.parametrize('pause_failure', [True, False])
async def test_observe_and_resolve_interleavings(pause_failure):
    async with database() as (services, engine):
        key = ('east', 'b')
        opener, observer = services
        await signal(opener, *key, True)
        selected = asyncio.Event()
        resume = asyncio.Event()
        # Pause after the SELECT is committed, before either worker's conditional update.
        execute = observer._execute

        async def after_select(ws, statement):
            result = await execute(ws, statement)
            if isinstance(statement, sa.sql.Select) and AlertIncident.__table__ in statement.get_final_froms():
                selected.set()
                await resume.wait()
            return result

        observer._execute = after_select
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(signal(observer, *key, pause_failure))
            await selected.wait()
            await signal(opener, *key, not pause_failure)
            resume.set()
        await check(services, engine, Counter({key: 2 if pause_failure else 1}), {key} if pause_failure else set())
