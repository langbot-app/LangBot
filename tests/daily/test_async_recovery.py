"""A second Host must distinguish an uncertain delivery from a safe retry."""

import asyncio
import datetime as dt
import uuid
from types import SimpleNamespace

import httpx
import pytest
import requests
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


class Unavailable(Exception):
    status_code = 503


class TimeoutWithStatus(TimeoutError):
    # A wrapped timeout retains a service status but does not prove non-delivery.
    status_code = 503


@pytest.mark.parametrize(
    'fault, expected_status, expected_reason',
    [
        pytest.param('lease', 'interrupted', 'host_lease_expired', marks=pytest.mark.contract('async_recovery')),
        pytest.param('cancel', 'cancelled', 'user_cancelled', marks=pytest.mark.contract('async_cancel')),
        pytest.param('ack_lost', 'failed', 'no acknowledgement', marks=pytest.mark.contract('async_unknown')),
        pytest.param('timeout_status', 'failed', 'ack timed out', marks=pytest.mark.contract('async_timeout_status')),
        pytest.param(
            'gateway_timeout', 'failed', 'gateway timeout', marks=pytest.mark.contract('async_gateway_timeout')
        ),
        pytest.param('gateway_error', 'failed', 'bad gateway', marks=pytest.mark.contract('async_gateway_error')),
        pytest.param('server_error', 'failed', 'server error', marks=pytest.mark.contract('async_server_error')),
        pytest.param('reset', 'failed', 'connection reset', marks=pytest.mark.contract('async_reset')),
        pytest.param('broken_pipe', 'failed', 'broken pipe', marks=pytest.mark.contract('async_broken_pipe')),
        pytest.param('httpx_connect', 'failed', 'connect timeout', marks=pytest.mark.contract('async_httpx_connect')),
        pytest.param('read_timeout', 'failed', 'read timeout', marks=pytest.mark.contract('async_read_timeout')),
        pytest.param(
            'requests_read', 'failed', 'read timeout', marks=pytest.mark.contract('async_requests_read_timeout')
        ),
        pytest.param(
            'requests_connect',
            'failed',
            'connect timeout',
            marks=pytest.mark.contract('async_requests_connect_timeout'),
        ),
        pytest.param('refused', 'failed', 'not connected', marks=pytest.mark.contract('async_retry')),
        pytest.param('unavailable', 'failed', 'unavailable', marks=pytest.mark.contract('async_unavailable')),
        pytest.param('unclassified', 'failed', 'ambiguous result', marks=pytest.mark.contract('async_unclassified')),
        pytest.param('cancel_unsent', 'cancelled', 'user_cancelled', marks=pytest.mark.contract('async_cancel_unsent')),
        pytest.param('edit', 'failed', 'not connected', marks=pytest.mark.contract('async_edit')),
        pytest.param('pause', 'failed', 'not connected', marks=pytest.mark.contract('async_pause')),
        pytest.param('exhausted', 'failed', 'unavailable', marks=pytest.mark.contract('async_exhausted')),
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
    retry = fault in ('refused', 'unavailable', 'requests_connect', 'httpx_connect', 'edit', 'pause', 'exhausted')
    periodic = fault in ('edit', 'pause')
    original = (workspace, 'bot', 'group', '42', [{'type': 'Plain', 'text': 'deliver once'}])
    replacement = (workspace, 'bot', 'group', '43', [{'type': 'Plain', 'text': 'edited message'}])

    async def send(scope, bot, kind, target, chain):
        payload = (scope, bot, kind, target, chain)
        attempts.append(payload)
        first_attempt = len(attempts) == 1
        rejected = fault == 'exhausted' or (first_attempt and (retry or fault == 'cancel_unsent'))
        if not rejected:
            receipts.append(payload)
        if first_attempt:
            entered.set()
            await release.wait()
            if fault == 'ack_lost':
                raise TimeoutError('no acknowledgement')
            if fault == 'timeout_status':
                raise TimeoutWithStatus('ack timed out')
            if fault == 'reset':
                raise ConnectionResetError('connection reset')
            if fault == 'broken_pipe':
                raise BrokenPipeError('broken pipe')
            if fault == 'httpx_connect':
                raise httpx.ConnectTimeout('connect timeout')
            if fault in ('gateway_timeout', 'gateway_error', 'server_error'):
                status, reason = {
                    'gateway_timeout': (504, 'gateway timeout'),
                    'gateway_error': (502, 'bad gateway'),
                    'server_error': (500, 'server error'),
                }[fault]
                request = httpx.Request('POST', 'https://gateway.invalid/send')
                raise httpx.HTTPStatusError(reason, request=request, response=httpx.Response(status, request=request))
            if fault == 'read_timeout':
                raise httpx.ReadTimeout('read timeout')
            if fault == 'requests_read':
                raise requests.exceptions.ReadTimeout('read timeout')
            if fault == 'requests_connect':
                raise requests.exceptions.ConnectTimeout('connect timeout')
            if fault == 'unclassified':
                raise RuntimeError('ambiguous result')
            if fault in ('refused', 'cancel', 'cancel_unsent', 'edit', 'pause'):
                # Also exercise a late retryable result after cancellation.
                raise ConnectionRefusedError('not connected')
        if fault == 'exhausted' or (fault == 'unavailable' and first_attempt):
            raise Unavailable('unavailable')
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
            schedule_type='interval' if periodic else 'once',
            run_at=None if periodic else due,
            interval_seconds=3600 if periodic else None,
            next_run_at=due,
            action_type='bot_message',
            action_spec_json={
                'type': 'bot_message',
                'bot_uuid': 'bot',
                'target': {'target_type': 'group', 'target_id': '42'},
                'message_chain': [{'type': 'Plain', 'text': 'deliver once'}],
            },
            retry_policy_json={'max_attempts': 3 if fault == 'exhausted' else 2, 'backoff_seconds': 60},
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
        elif fault in ('cancel', 'cancel_unsent'):
            assert await second.repository.cancel_run(workspace, task.uuid, run.uuid)
            assert not second.cancel_run(run.uuid)  # The work is running on the first host.
        elif fault == 'edit':
            # Change the recipient during the first send, before its failure reaches the owner.
            edited = {**task.action_spec_json, 'target': {'target_type': 'group', 'target_id': '43'}}
            await second.repository.update_task(workspace, task.uuid, action_spec_json=edited)

        release.set()
        await asyncio.wait_for(worker, 5)
        await first.shutdown()
        stored = await second.repository.get_run(workspace, task.uuid, run.uuid)
        assert (stored.status, stored.status_reason) == (expected_status, expected_reason)
        if retry:
            assert stored.error_bucket == 'temporary_unavailable'

        async def recover_after(seconds):
            clock.advance(seconds)
            await second.load_horizon()
            await asyncio.gather(*second._in_flight)

        async def verify_backoff(attempt, delay):
            pending = [
                r for r in await second.repository.list_runs(workspace, task.uuid) if r.status == 'retry_scheduled'
            ]
            (scheduled,) = pending
            assert scheduled.attempt == attempt and scheduled.trigger_source == 'retry'
            assert scheduled.scheduled_for == clock.utc_now() + dt.timedelta(seconds=delay)
            await recover_after(delay - 1)
            assert attempts == [original] * (attempt - 1) and not receipts
            assert await second.repository.list_due_retries(clock.utc_now()) == []
            clock.advance(1)
            assert await second.repository.list_due_retries(clock.utc_now()) == [(workspace, task.uuid, scheduled.uuid)]
            await recover_after(0)

        if fault == 'edit':
            # Edit again during backoff. Only the latest content may reach the new recipient.
            current = await second.repository.get_task(workspace, task.uuid)
            edited = {**current.action_spec_json, 'message_chain': [{'type': 'Plain', 'text': 'edited message'}]}
            await second.repository.update_task(workspace, task.uuid, action_spec_json=edited)
        elif fault == 'pause':
            await second.repository.pause_task(workspace, task.uuid)

        expected = [(1, expected_status)]
        expected_attempts = [original]
        expected_receipts = [] if fault in ('cancel_unsent', 'pause', 'exhausted') else [original]
        if retry:
            await verify_backoff(2, 60)
            if fault == 'pause':
                expected.append((2, 'skipped'))
            elif fault == 'exhausted':
                await verify_backoff(3, 120)
                expected.extend([(2, 'failed'), (3, 'failed')])
                expected_attempts.extend([original, original])
            else:
                expected.append((2, 'completed'))
                if fault == 'edit':
                    expected_receipts = [replacement]
                expected_attempts.extend(expected_receipts)
            assert attempts == expected_attempts and receipts == expected_receipts

        # At +1 and beyond the next possible retry, repeated recovery cannot create new attempts.
        await recover_after(1)
        await recover_after(240)
        runs = await second.repository.list_runs(workspace, task.uuid)
        # Drive recovery before checking the bucket so failures show the actual duplicate receipt.
        assert receipts == expected_receipts, (stored.error_bucket, len(attempts), len(receipts))
        assert attempts == expected_attempts
        if not retry and fault not in ('cancel', 'cancel_unsent'):
            assert stored.error_bucket == 'delivery_unknown'
        assert sorted((item.attempt, item.status) for item in runs) == expected
        if fault == 'pause':
            (skipped,) = [r for r in runs if r.attempt == 2]
            assert (skipped.error_bucket, skipped.status_reason) == ('skipped', 'task_not_active')
        if fault == 'exhausted':
            assert all(r.error_bucket == 'temporary_unavailable' and r.status_reason == 'unavailable' for r in runs)
        async with peer.connect() as conn:
            assert (await conn.execute(sa.select(ScheduledWorkspaceCounter.running_count))).scalar_one() == 0
    finally:
        release.set()
        await first.shutdown()
        await second.shutdown()
        await owner.dispose()
        await peer.dispose()
