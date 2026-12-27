"""Deterministic admission and shutdown checks with a held Runner stream."""

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import time

import pytest

from langbot.pkg.agent.runner.handoff import EventHandoff

pytestmark = pytest.mark.asyncio


async def test_slow_stream_does_not_block_another_workspace_or_overclaim():
    tenant = ContextVar('tenant', default=None)
    work = {'slow': 1}
    started = asyncio.Event()
    finished = asyncio.Event()
    stopped = asyncio.Event()
    release = asyncio.Event()
    active = Counter()
    calls = []

    @asynccontextmanager
    async def scope(workspace):
        assert tenant.get() is None
        marker = tenant.set(workspace)
        try:
            yield
        finally:
            tenant.reset(marker)

    def binding(workspace):
        return SimpleNamespace(
            workspace_uuid=workspace, instance_uuid='test', placement_generation=1, write_fenced=False
        )

    async def claim(*, workspace_id):
        assert tenant.get() == workspace_id
        if not work.get(workspace_id):
            return None
        work[workspace_id] -= 1
        calls.append(workspace_id)
        return dict(run_id=f'eba_{len(calls)}', claim_token='claim', deadline_at=time.time() + 120)

    async def execute(execution, claim, deadline):
        workspace = execution.workspace_uuid
        assert tenant.get() == workspace
        active[workspace] += 1
        try:
            if workspace == 'short':
                finished.set()
            else:
                started.set()
                await release.wait()
        finally:
            active[workspace] -= 1
            if workspace == 'slow':
                stopped.set()

    directory = SimpleNamespace(
        list_active_execution_bindings=AsyncMock(return_value=[binding('slow')]),
        list_active_execution_workspace_uuids=AsyncMock(return_value=['slow']),
        get_execution_binding=AsyncMock(side_effect=binding),
    )
    app = SimpleNamespace(
        workspace_service=directory, persistence_mgr=SimpleNamespace(tenant_scope=scope), logger=Mock()
    )
    store = SimpleNamespace(
        has_pending_handoffs=AsyncMock(side_effect=lambda w: bool(work.get(w))), claim_handoff=claim
    )
    runner = SimpleNamespace(journal=SimpleNamespace(_get_run_ledger_store=lambda: store))
    consumer = EventHandoff(app, runner)
    consumer._execute = execute
    supervisor = asyncio.create_task(consumer.serve())
    try:
        await asyncio.wait_for(started.wait(), 2)
        work['short'] = 1
        consumer._notify('short')
        await asyncio.wait_for(finished.wait(), 2)
        assert not stopped.is_set() and calls == ['slow', 'short']
        work.update({str(i): 20 for i in range(12)})
        for i in range(12):
            consumer._notify(str(i))
        async with asyncio.timeout(2):
            while sum(active.values()) != consumer.MAX_ACTIVE:
                await asyncio.sleep(0.001)
        assert len(calls) == consumer.MAX_ACTIVE + 1
        assert len(set(calls[2:])) == consumer.MAX_ACTIVE - 1
    finally:
        supervisor.cancel()
        with pytest.raises(asyncio.CancelledError):
            await supervisor
    assert stopped.is_set() and not any(active.values()) and tenant.get() is None
    app.logger.warning.assert_not_called()


async def test_reconcile_without_wakeup_rechecks_placement_and_does_not_claim_a_fenced_workspace():
    from contextlib import nullcontext

    first_scan = asyncio.Event()
    reached = asyncio.Event()
    pending = set()
    claimants = []

    async def probe(workspace):
        first_scan.set()
        return workspace in pending

    async def bind(workspace):
        if workspace == 'moved':
            raise PermissionError('placement changed')
        return SimpleNamespace(instance_uuid='instance', placement_generation=2)

    async def claim(*, workspace_id):
        claimants.append(workspace_id)
        reached.set()
        return None

    directory = SimpleNamespace(
        list_active_execution_workspace_uuids=AsyncMock(return_value=['moved', 'active']),
        get_execution_binding=AsyncMock(side_effect=bind),
    )
    app = SimpleNamespace(
        workspace_service=directory,
        persistence_mgr=SimpleNamespace(tenant_scope=lambda _: nullcontext()),
        logger=Mock(),
    )
    store = SimpleNamespace(has_pending_handoffs=probe, claim_handoff=claim)
    worker = EventHandoff(app, SimpleNamespace(journal=SimpleNamespace(_get_run_ledger_store=lambda: store)))
    worker.RECONCILE_SECONDS = 0.03
    task = asyncio.create_task(worker.serve())
    try:
        await asyncio.wait_for(first_scan.wait(), 2)
        directory.get_execution_binding.assert_not_called()
        # A different process writes the queue. No local notification arrives.
        pending.update(('moved', 'active'))
        await asyncio.wait_for(reached.wait(), 2)
        assert directory.list_active_execution_workspace_uuids.await_count >= 2
        assert {call.args[0] for call in directory.get_execution_binding.await_args_list} == pending
        assert set(claimants) == {'active'}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
