"""A second Host must distinguish an uncertain delivery from a safe retry."""

import asyncio
import datetime as dt
import uuid
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity import persistence
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.schedule import ScheduledWorkspaceCounter
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from langbot.pkg.platform.schedule_executor import BotMessageScheduledExecutor
from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.engine import SchedulerEngine
from langbot.pkg.utils import importutil
from langbot.pkg.utils.execution_lease import run_execution_lease_tick

pytestmark = [pytest.mark.daily_journey, pytest.mark.asyncio]


@pytest.mark.parametrize(
    'fault, expected_status, expected_reason',
    [
        pytest.param('lease', 'interrupted', 'host_lease_expired', marks=pytest.mark.contract('async_recovery')),
        pytest.param('cancel', 'cancelled', 'user_cancelled', marks=pytest.mark.contract('async_cancel')),
        pytest.param('ack_lost', 'failed', 'no acknowledgement', marks=pytest.mark.contract('async_unknown')),
        pytest.param('refused', 'failed', 'not connected', marks=pytest.mark.contract('async_retry')),
    ],
)
async def test_delivery_during_handover(tmp_path, fault, expected_status, expected_reason):
    """Hold the first send open while another DB connection acts on the same run.

    Only the platform transport is a fixture. Its receipts count accepted messages
    independently of LangBot's outcome and are intentionally not deduplicated.
    """
    workspace = str(uuid.uuid4())
    clock = FakeClock(dt.datetime(2026, 1, 1, 9))
    entered = asyncio.Event()
    release = asyncio.Event()
    attempts = []
    receipts = []

    async def send(scope, bot, kind, target, chain):
        payload = (scope, bot, kind, target, chain)
        attempts.append(payload)
        if fault != 'refused' or len(attempts) > 1:
            receipts.append(payload)
        if len(attempts) == 1:
            entered.set()
            await release.wait()
            if fault == 'ack_lost':
                raise TimeoutError('no acknowledgement')
            if fault in ('refused', 'cancel'):
                # Also exercise a late retryable result after cancellation.
                raise ConnectionError('not connected')
        return {'message_id': 'sent'}

    service = SimpleNamespace(get_bot=lambda *args, **kwargs: {'enable': True}, send_message=send)
    url = f'sqlite+aiosqlite:///{tmp_path / "handover.db"}'
    owner, peer = create_async_engine(url), create_async_engine(url)
    first = SchedulerEngine(SchedulerRepository(owner), clock=clock)
    second = SchedulerEngine(SchedulerRepository(peer), clock=clock)
    for scheduler in (first, second):
        scheduler.registry.register('bot_message', BotMessageScheduledExecutor(SimpleNamespace(bot_service=service)))
    try:
        importutil.import_modules_in_pkg(persistence)
        async with owner.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(sa.insert(Workspace).values(uuid=workspace, instance_uuid='i', name='W', slug='w'))
        due = clock.utc_now()
        task = await first.repository.create_task(
            workspace,
            name='handover',
            schedule_type='once',
            run_at=due,
            next_run_at=due,
            action_type='bot_message',
            action_spec_json={
                'type': 'bot_message',
                'bot_uuid': 'bot',
                'target': {'target_type': 'group', 'target_id': '42'},
                'message_chain': [{'type': 'Plain', 'text': 'deliver once'}],
            },
            retry_policy_json={'max_attempts': 2, 'backoff_seconds': 60},
        )
        # Both wheels know the occurrence before either host claims it.
        await second.load_horizon()
        clock.advance(1)
        (worker,) = await first.tick_once()
        await asyncio.wait_for(entered.wait(), 5)
        (run,) = await second.repository.list_runs(workspace, task.uuid)
        assert run.status == 'running'
        await asyncio.gather(*await second.tick_once())
        assert len(attempts) == 1
        if fault == 'lease':
            expires = run.execution_lease_expires_at
            assert await run_execution_lease_tick(peer, now=expires - dt.timedelta(seconds=1), owner_id='peer') == 0
            assert await run_execution_lease_tick(peer, now=expires + dt.timedelta(seconds=1), owner_id='peer') == 1
            assert await run_execution_lease_tick(peer, now=expires + dt.timedelta(seconds=2), owner_id='peer') == 0
        elif fault == 'cancel':
            assert await second.repository.cancel_run(workspace, task.uuid, run.uuid)
            assert not second.cancel_run(run.uuid)  # The work is running on the first host.

        release.set()
        await asyncio.wait_for(worker, 5)
        await first.shutdown()
        stored = await second.repository.get_run(workspace, task.uuid, run.uuid)
        assert (stored.status, stored.status_reason) == (expected_status, expected_reason)
        if fault in ('lease', 'ack_lost'):
            assert stored.error_bucket == 'delivery_unknown'

        clock.advance(61)
        for _ in range(2):
            await second.load_horizon()
            await asyncio.gather(*second._in_flight)
        runs = await second.repository.list_runs(workspace, task.uuid)
        expected = [(1, expected_status)]
        if fault == 'refused':
            expected.append((2, 'completed'))
        assert sorted((item.attempt, item.status) for item in runs) == expected
        assert len(attempts) == len(expected)
        assert receipts == [(workspace, 'bot', 'group', '42', [{'type': 'Plain', 'text': 'deliver once'}])]
        async with peer.connect() as conn:
            assert (await conn.execute(sa.select(ScheduledWorkspaceCounter.running_count))).scalar_one() == 0
    finally:
        release.set()
        await first.shutdown()
        await second.shutdown()
        await owner.dispose()
        await peer.dispose()
