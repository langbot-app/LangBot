"""Only independent point reads waiting for checkout may share a snapshot."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

from langbot.pkg.persistence.pending_reads import UNGROUPED, read_pending, workspace_lookup


lookup = workspace_lookup(sa.select(sa.column('key')), sa.column('workspace'), sa.column('key'))


class Manager:
    def __init__(self):
        self._pending_workspace_reads = {}
        self.can_group_workspace_reads = Mock(return_value=True)
        self.get_db_engine = Mock()
        engine = self.get_db_engine.return_value.sync_engine
        engine.dialect.default_isolation_level = 'READ COMMITTED'
        engine.get_execution_options.return_value = {}
        self.checkout = asyncio.Event()
        self.sent = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = []
        self.tasks = []
        self.error = None

    @asynccontextmanager
    async def tenant_uow(self, workspace):
        await self.checkout.wait()
        yield self

    async def execute(self, statement, params):
        keys = tuple(sorted(params['read_keys']))
        self.calls.append((params['read_workspace'], keys))
        version = len(self.calls)
        self.sent.set()
        await self.release.wait()
        if self.error:
            raise self.error
        return [(key, version) for key in reversed(keys) if key != 'missing']

    async def start(self, key, workspace='ws', statement=lookup):
        task = asyncio.create_task(read_pending(self, workspace, statement, key))
        self.tasks.append(task)
        await asyncio.sleep(0)  # Let this caller reach its first suspension with checkout still gated.
        return task


@pytest.fixture
async def reads():
    manager = Manager()
    try:
        yield manager
    finally:
        for task in manager.tasks:
            task.cancel()
        await asyncio.gather(*manager.tasks, return_exceptions=True)
        assert not manager._pending_workspace_reads


async def test_read_group_closes_before_select_and_dispatches_by_key(reads):
    pending = [await reads.start(key) for key in ('a', 'b', 'b', 'missing')]
    reads.checkout.set()
    await asyncio.wait_for(reads.sent.wait(), 2)
    late = await reads.start('a')
    reads.release.set()
    assert await asyncio.gather(*pending) == [('a', 1), ('b', 1), ('b', 1), None]
    assert await late == ('a', 2)
    assert len(reads.calls) == 2
    assert reads.calls[0][1] == ('a', 'b', 'missing')


async def test_workspace_and_statement_partition_read_groups(reads):
    await reads.start('a')
    await reads.start('b', workspace='other')
    await reads.start('c', statement=lookup.where(sa.true()))
    reads.checkout.set()
    reads.release.set()
    await asyncio.gather(*reads.tasks)
    assert sorted(reads.calls) == [('other', ('b',)), ('ws', ('a',)), ('ws', ('c',))]


async def test_waiter_cancellation_is_local_and_leader_cancellation_releases_waiters(reads):
    leader, cancelled, survivor = [await reads.start(key) for key in ('a', 'b', 'c')]
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert not leader.done() and not survivor.done()
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    assert await asyncio.wait_for(survivor, 2) is UNGROUPED


async def test_failed_group_falls_back_without_sharing_error_parameters(reads):
    leader, waiter = await reads.start('a'), await reads.start('b')
    reads.error = RuntimeError('query parameters')
    reads.checkout.set()
    reads.release.set()
    assert await leader is UNGROUPED
    assert await asyncio.wait_for(waiter, 2) is UNGROUPED
    with pytest.raises(RuntimeError) as raised:
        await read_pending(reads, 'ws', lookup, 'a')
    assert raised.value is reads.error


async def test_full_group_cannot_remove_a_newer_checkout(reads, monkeypatch):
    monkeypatch.setattr('langbot.pkg.persistence.pending_reads._MAX_READERS', 2)
    first, second, third = [await reads.start(key) for key in ('a', 'b', 'c')]
    reads.checkout.set()
    reads.release.set()
    assert await asyncio.gather(first, second, third) == [('a', 1), ('b', 1), ('c', 2)]
    assert reads.calls == [('ws', ('a', 'b')), ('ws', ('c',))]


@pytest.mark.parametrize('error_type', [TimeoutError, PoolTimeout])
async def test_checkout_error_is_retained_for_the_owner(reads, monkeypatch, error_type):
    failure = error_type('checkout')

    @asynccontextmanager
    async def unavailable(workspace):
        await reads.checkout.wait()
        raise failure
        yield

    monkeypatch.setattr(reads, 'tenant_uow', unavailable)
    first, second = await reads.start('a'), await reads.start('b')
    reads.checkout.set()
    with pytest.raises(error_type) as raised:
        await first
    assert raised.value is failure
    if error_type is PoolTimeout:
        with pytest.raises(PoolTimeout) as other:
            await second
        assert other.value is not failure
    else:
        assert await second is UNGROUPED


async def test_ineligible_or_snapshot_reads_do_not_enter_group(reads):
    reads.checkout.set()
    reads.release.set()
    reads.can_group_workspace_reads.return_value = False
    assert await read_pending(reads, 'ws', lookup, 'a') is UNGROUPED
    reads.can_group_workspace_reads.return_value = True
    assert await read_pending(reads, 'ws', lookup, 'a', ledger_engine=object()) is UNGROUPED
    reads.get_db_engine().sync_engine.get_execution_options.return_value = {'isolation_level': 'REPEATABLE READ'}
    assert await read_pending(reads, 'ws', lookup, 'b') is UNGROUPED
    reads.get_db_engine().sync_engine.get_execution_options.return_value = {}
    del reads.get_db_engine().sync_engine.dialect.default_isolation_level
    assert await read_pending(reads, 'ws', lookup, 'c') is UNGROUPED
    assert reads.calls == []


@pytest.mark.parametrize('invalidated', [True, False])
async def test_ledger_only_retries_a_disconnected_scope_setup(reads, monkeypatch, invalidated):
    failure = DBAPIError(None, None, RuntimeError('failed to set scope'), connection_invalidated=invalidated)

    @asynccontextmanager
    async def disconnected():
        await reads.checkout.wait()
        raise failure
        yield

    monkeypatch.setattr(reads, '_ledger_read_transaction', disconnected, raising=False)
    first, second = [
        asyncio.create_task(read_pending(reads, 'ws', lookup, 'same', ledger_engine=reads.get_db_engine()))
        for _ in range(2)
    ]
    reads.tasks.extend([first, second])
    await asyncio.sleep(0)
    reads.checkout.set()
    if invalidated:
        assert await first is UNGROUPED
    else:
        with pytest.raises(DBAPIError) as exc:
            await first
        assert exc.value is failure
    assert await second is UNGROUPED
    assert not reads.calls
