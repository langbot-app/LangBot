"""Share only the checkout preceding a fresh Workspace point lookup."""

import asyncio
from typing import Any

from sqlalchemy import Select, bindparam
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

from ..utils import perf

UNGROUPED = object()
_MAX_READERS = 32


def workspace_lookup(statement: Select, workspace_column, key_column) -> Select:
    """Build a reusable lookup. Only the parameters belong to a particular group."""
    return statement.where(
        workspace_column == bindparam('read_workspace'),
        key_column.in_(bindparam('read_keys', expanding=True)),
    )


async def read_pending(manager, workspace_uuid: str, statement: Select, key: str, *, ledger_engine=None) -> Any:
    """Read one row keyed by its first column, or ask the caller to use its usual path.

    Each reader must have its own permission to do the lookup. The statement
    identifies the projection and must depend only on the Workspace and keys.
    Only the leader owns a transaction. There is no timer or completed cache.
    """
    eligible = getattr(manager, 'can_group_workspace_reads', None)
    if not workspace_uuid or not callable(eligible) or eligible(workspace_uuid) is not True:
        return UNGROUPED
    engine = manager.get_db_engine()
    if ledger_engine is not None and ledger_engine is not engine:
        return UNGROUPED
    loop = asyncio.get_running_loop()
    group = (loop, engine, workspace_uuid, statement, ledger_engine is not None)
    pending = manager._pending_workspace_reads
    readers = pending.get(group)
    if readers is not None:
        waiter = loop.create_future()
        readers.append((key, waiter))
        if len(readers) == _MAX_READERS:
            del pending[group]
        started = perf.start()
        row, released = await waiter
        if started and released:
            perf.record('db.waiter_wakeup', released)
            perf.record('db.pending_wait', started, finished_ns=released)
        return row

    readers = [(key, None)]
    pending[group] = readers
    published = None
    keys = set()
    try:
        # The host ledger uses the same OSS begin hook as its standalone
        # session, plus an explicit Workspace predicate. All tenant lookups
        # retain the scoped session and its statement validation.
        transaction = (
            manager._ledger_read_transaction()
            if ledger_engine is not None
            else manager.grouped_read_uow(workspace_uuid)
        )
        setup = perf.start()
        async with transaction as uow:
            # Seal before SELECT. A later cancellation or revocation check
            # must never join a query that could already have a snapshot.
            if pending.get(group) is readers:
                del pending[group]
            if setup:
                perf.record('db.pending_setup', setup)
            keys = {item for item, waiter in readers if waiter is None or not waiter.cancelled()}
            result = await uow.execute(statement, {'read_workspace': workspace_uuid, 'read_keys': tuple(keys)})
            rows = {row[0]: row for row in result}
            exiting = perf.start()
        if exiting:
            perf.record('db.pending_exit', exiting)
        published = rows
        return rows.get(key)
    except Exception as exc:
        if not keys and ledger_engine is not None and isinstance(exc, DBAPIError) and exc.connection_invalidated:
            # Lost during checkout or scope setup, before any business SQL.
            # Retry each independent read once through the normal pre-ping.
            return UNGROUPED
        if not keys and isinstance(exc, PoolTimeout):
            # A second checkout would restart the timeout for every waiter.
            # Preserve the owner's error without sharing its traceback.
            for _, waiter in readers:
                if waiter is not None and not waiter.done():
                    waiter.set_exception(PoolTimeout('Timed out acquiring a connection for a Workspace read'))
            raise
        if len(keys) <= 1:
            raise
        # Never surface a grouped SQL error with another Run's parameters.
        # Each caller repeats its own read, retaining its original error path.
        return UNGROUPED
    finally:
        if pending.get(group) is readers:
            del pending[group]
        released = perf.start()
        for item, waiter in readers:
            if waiter is not None and not waiter.done():
                waiter.set_result((UNGROUPED if published is None else published.get(item), released))
