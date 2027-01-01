"""Per-engine write admission, transaction budgets and lock-contention retries."""

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial, wraps
import logging
import random
import sys
from time import monotonic, perf_counter

from sqlalchemy import event
from sqlalchemy.pool import NullPool, StaticPool

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from ..utils import perf


# Reuse the split status slot for short, deadline-bound writes. Event and
# outcome remain separate transactions so lease recovery can see the event.
# A Runner fails its whole turn when a steering acknowledgement misses the deadline.
_STATUS_WRITES = frozenset(
    {
        'monitoring.update_message_status',
        'ledger.append_terminal_event',
        'ledger.finalize_run',
        'event_log.acknowledge_steering_deliveries',
    }
)


class _WriterQueue(asyncio.Lock):
    owner: asyncio.Task | None = None

    async def acquire(self):
        if self.owner is asyncio.current_task():
            raise RuntimeError('A queued SQLite writer cannot open an independent write transaction in the same task')
        with perf.span('db.write_queue'):
            await super().acquire()
        self.owner = asyncio.current_task()
        return True

    def release(self):
        self.owner = None
        super().release()


def enable_sqlite_write_queue(engine: AsyncEngine, *, monitoring=True, separate_status=False) -> None:
    engine.update_execution_options(
        langbot_sqlite_write_queue=_WriterQueue(),
        langbot_queue_monitoring=monitoring,
        langbot_status_queue=_WriterQueue() if separate_status and not isinstance(engine.pool, StaticPool) else None,
    )


@dataclass
class _Sample:
    owner: asyncio.Task
    # An independent transaction (e.g. lease registration) can use another
    # connection in this task. Match the first DML to the connection committing.
    first: dict = field(default_factory=dict)
    summary_seconds: float = 0
    committing: object = None
    result: tuple | None = None


_sample = ContextVar('_sqlite_write_sample', default=None)
_log = logging.getLogger(__name__)


def _owned_sample():
    sample = _sample.get()
    return sample if sample is not None and sample.owner is asyncio.current_task() else None


def enable_sqlite_write_timing(engine: AsyncEngine) -> None:
    engine.update_execution_options(langbot_sqlite_write_timing=True)

    @event.listens_for(engine.sync_engine, 'before_cursor_execute')
    def before(connection, cursor, sql, params, context, many):
        sample = _owned_sample()
        if (
            sample is not None
            and connection not in sample.first
            and (context.isinsert or context.isupdate or context.isdelete)
        ):
            context._langbot_first_write_start = perf_counter()

    @event.listens_for(engine.sync_engine, 'after_cursor_execute')
    def after(connection, cursor, sql, params, context, many):
        start = getattr(context, '_langbot_first_write_start', None)
        if start is not None:
            _owned_sample().first[connection] = (start, perf_counter())

    @event.listens_for(engine.sync_engine, 'commit')
    def committing(connection):
        sample = _owned_sample()
        if sample is not None:
            sample.committing = connection


def timed_summary(method):
    @wraps(method)
    async def wrapped(*args, **kwargs):
        sample = _owned_sample()
        if sample is None:
            return await method(*args, **kwargs)
        start = perf_counter()
        try:
            return await method(*args, **kwargs)
        finally:
            sample.summary_seconds += perf_counter() - start

    return wrapped


async def commit_write(transaction):
    # The connection can be checked in during commit. Keep its full hold
    # interval and this overlapping interval attached to the same parent.
    started = perf.start()
    try:
        await transaction.commit()
    except BaseException as exc:
        if started:
            outcome = 'cancelled' if isinstance(exc, asyncio.CancelledError) else 'error'
            perf.record('db.commit', started, outcome=outcome)
        raise
    if started:
        perf.record('db.commit', started)
    sample = _owned_sample()
    if sample is not None:
        first = sample.first.pop(sample.committing, None)
        sample.result = (*first, perf_counter()) if first is not None else None


@asynccontextmanager
async def _timed_slot(slot, operation, queued):
    requested = perf_counter()
    sample = _Sample(asyncio.current_task())
    async with slot:
        admitted = perf_counter()
        token = _sample.set(sample)
        try:
            yield
        finally:
            _sample.reset(token)
    if sample.result is not None:
        started, written, committed = sample.result
        _log.info(
            'sqlite_write_timing op=%s queue_ms=%.3f before_write_ms=%.3f through_commit_ms=%.3f first_dml_ms=%.3f summary_ms=%.3f',
            operation,
            (admitted - requested) * 1000 if queued else 0,
            (written - admitted) * 1000,
            (committed - written) * 1000,
            (written - started) * 1000,
            sample.summary_seconds * 1000,
        )


def write_slot(engine: AsyncEngine, operation: str = 'ledger', *, reuse_owned: bool = False):
    options = engine.sync_engine.get_execution_options()
    queue = options.get('langbot_sqlite_write_queue')
    if queue is None and operation == 'artifact.upload' and engine.dialect.name == 'sqlite':
        # Wait for a large upload writer before checking a connection out of the pool.
        queue = options.get('langbot_sqlite_artifact_upload_queue')
        if queue is None:
            queue = _WriterQueue()
            engine.update_execution_options(langbot_sqlite_artifact_upload_queue=queue)
    if operation.startswith('monitoring.') and not options.get('langbot_queue_monitoring'):
        queue = None
    status_queue = options.get('langbot_status_queue')
    if queue is not None and status_queue is not None:
        # Nested writes must still see the slot the current task already owns.
        task = asyncio.current_task()
        if status_queue.owner is task or (operation in _STATUS_WRITES and queue.owner is not task):
            queue = status_queue
    if reuse_owned and queue is not None and queue.owner is asyncio.current_task():
        queue = None
    slot = queue or nullcontext()
    return _timed_slot(slot, operation, queue is not None) if options.get('langbot_sqlite_write_timing') else slot


_Deadline = float | Callable[[], float | None] | None
_write_deadlines = ContextVar[tuple[_Deadline, ...]]('persistence_write_deadlines', default=())
_ATTEMPT_SLICE_MS = 250
_CLEANUP_SECONDS = 1.0


class PersistenceWriteTimeoutError(TimeoutError):
    """A writer exhausted its admission or retry budget."""


@contextmanager
def persistence_write_deadline(deadline_monotonic: _Deadline, *, override: bool = False):
    outer = () if override else _write_deadlines.get()
    token = _write_deadlines.set((*outer, deadline_monotonic))
    try:
        yield
    finally:
        _write_deadlines.reset(token)


def _current_deadline():
    values = (source() if callable(source) else source for source in _write_deadlines.get())
    return min((value for value in values if value is not None), default=None)


@asynccontextmanager
async def _write_timer(deadline, operation_name):
    """Recheck the live budget before interrupting the task that owns the slot."""
    end = deadline()
    dynamic = any(callable(source) for source in _write_deadlines.get())
    if end is None and not dynamic:
        yield
        return

    loop = asyncio.get_running_loop()
    handle = None
    timer = asyncio.timeout(None)

    getter_error = None

    def arm(end):
        nonlocal handle
        remaining = None if end is None else end - monotonic()
        if not dynamic or (remaining is not None and remaining <= 0):
            timer.reschedule(None if remaining is None else loop.time() + max(0, remaining))
        else:
            handle = loop.call_later(0.25 if remaining is None else min(remaining, 0.25), refresh)

    def refresh():
        nonlocal getter_error
        try:
            arm(deadline())
        except Exception as exc:
            getter_error = exc
            timer.reschedule(loop.time())

    try:
        async with timer:
            if end is not None and end <= monotonic():
                raise PersistenceWriteTimeoutError(operation_name)
            arm(end)
            yield
    except TimeoutError as exc:
        if getter_error is not None:
            raise getter_error
        if timer.expired():
            raise PersistenceWriteTimeoutError(operation_name) from exc
        raise
    finally:
        if handle is not None:
            handle.cancel()
        # Break arm -> refresh -> arm so a finished timer releases its task immediately.
        del refresh


def is_independent_write_connection(connection) -> bool:
    return connection is not None and bool(connection.get_execution_options().get('langbot_independent_write_tx'))


def _keep_aiosqlite_connection_on_cancel(context):
    # aiosqlite serializes rollback behind an interrupted call on its worker.
    # Discarding a healthy checkout here would also destroy a private memory database.
    if (
        isinstance(context.original_exception, asyncio.CancelledError)
        and context.connection is not None
        and context.connection.get_execution_options().get('langbot_aiosqlite_write')
    ):
        context.is_disconnect = False


def _is_lock_contention(exc):
    import sqlite3

    driver = getattr(exc, 'orig', exc)
    if not isinstance(driver, sqlite3.OperationalError):
        return False
    code = getattr(driver, 'sqlite_errorcode', None)
    if code is not None:
        return code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    message = str(driver).lower()
    return message == 'database is locked' or message.split(':', 1)[0] == 'database table is locked'


async def _cleanup(action, *, invalidate=None, bounded=True):
    """Release resources without replacing the write's result or primary error."""
    primary = sys.exception()
    try:
        async with asyncio.timeout(_CLEANUP_SECONDS if bounded else None):
            await action()
        return True
    except BaseException as exc:
        _log.warning('Write transaction cleanup failed: %s', action, exc_info=True)
        if invalidate is not None:
            await _cleanup(invalidate)
        if not isinstance(exc, Exception) and primary is None:
            raise
        return False


async def _slice_busy_timeout(stack, connection, deadline, *, restore_timeout=True):
    driver = None
    if connection.dialect.driver == 'aiosqlite':
        driver = (await connection.get_raw_connection()).driver_connection

    async def busy_timeout(value=None):
        sql = 'PRAGMA busy_timeout' if value is None else f'PRAGMA busy_timeout={value}'
        if driver is None:
            return (await connection.exec_driver_sql(sql)).scalar_one()
        # Execute and drain this single-row PRAGMA in one worker round trip.
        with perf.span('db.sql', operation='pragma'):
            return (await driver.execute_fetchall(sql))[0][0]

    original = await busy_timeout()
    timeout = min(original, _ATTEMPT_SLICE_MS, max(0, int((deadline() - monotonic()) * 1000)))
    if timeout == original:
        return

    async def restore():
        if not connection.invalidated and not connection.closed:
            await busy_timeout(original)

    async def discard():
        try:
            await connection.invalidate()
        finally:
            if not connection.closed and not connection.invalidated:
                connection.sync_connection.detach()

    # Cancellation can arrive after SQLite applies the change but before the worker replies.
    if restore_timeout:
        stack.push_async_callback(_cleanup, restore, invalidate=discard)
    await busy_timeout(timeout)


async def run_write_transaction(
    engine,
    operation,
    *,
    session_factory=None,
    operation_name='ledger',
    budget_seconds=None,
    max_attempts=None,
    base_delay_seconds=None,
    max_delay_seconds=None,
    retry_predicate=None,
    reuse_owned_slot=False,
):
    """Run and commit an operation in a fresh session per attempt.

    Operations must leave commit to this helper and external effects to the caller. A retry
    predicate can further restrict which lock failures are safe to replay.
    """
    sqlite = engine.dialect.name == 'sqlite'
    started = monotonic()
    memory = (
        sqlite
        and isinstance(engine.pool, StaticPool)
        and (engine.url.database in (None, '', ':memory:', 'file::memory:') or engine.url.query.get('mode') == 'memory')
    )
    pooled = sqlite and not isinstance(engine.pool, NullPool)
    aiosqlite = sqlite and engine.dialect.driver == 'aiosqlite'
    # SQLAlchemy dispatches handle_error on the dialect. Key the registration
    # by that same object: a disposed Engine's id can be reused while its
    # dialect and the corresponding listener are still alive.
    if aiosqlite and not event.contains(engine.dialect, 'handle_error', _keep_aiosqlite_connection_on_cancel):
        event.listen(engine.dialect, 'handle_error', _keep_aiosqlite_connection_on_cancel)

    def deadline():
        end = _current_deadline()
        if budget_seconds is not None:
            limit = started + budget_seconds
            return limit if end is None else min(end, limit)
        return started + 5.0 if end is None and sqlite else end

    attempts = 32 if max_attempts is None else max_attempts
    delay = 0.01 if base_delay_seconds is None else base_delay_seconds
    delay_cap = 0.25 if max_delay_seconds is None else max_delay_seconds
    if attempts < 1 or min(delay, delay_cap) < 0:
        raise ValueError('Write attempts must be positive and delays non-negative')
    factory = session_factory or partial(AsyncSession, engine, expire_on_commit=False)
    for attempt in range(1, attempts + 1):
        session = None
        async with AsyncExitStack() as stack:
            try:
                async with _write_timer(deadline, operation_name):
                    await stack.enter_async_context(write_slot(engine, operation_name, reuse_owned=reuse_owned_slot))
                    if sqlite:
                        # Pin the checkout through commit and restoration of its busy handler.
                        connection = await engine.connect()
                        await connection.execution_options(langbot_independent_write_tx=True)
                        stack.push_async_callback(
                            _cleanup,
                            connection.close,
                            bounded=not memory,
                            invalidate=None if memory else connection.invalidate,
                        )
                    session = factory()
                    stack.push_async_callback(
                        _cleanup, session.close, bounded=not memory, invalidate=None if memory else session.invalidate
                    )
                    if sqlite:
                        session.bind = connection
                        session.sync_session.bind = connection.sync_connection
                        if memory:
                            await connection.execution_options(langbot_aiosqlite_write=True)
                        await session.connection()
                        if not memory:
                            await _slice_busy_timeout(stack, connection, deadline, restore_timeout=pooled)
                            if aiosqlite:
                                await connection.execution_options(langbot_aiosqlite_write=True)
                    result = await operation(session)
                    if session.in_transaction():
                        await commit_write(session)
                    return result
            except BaseException as exc:
                rolled_back = session is None or await _cleanup(
                    session.rollback, bounded=not memory, invalidate=None if memory else session.invalidate
                )
                if (
                    not rolled_back
                    or not sqlite
                    or not _is_lock_contention(exc)
                    or (retry_predicate and not retry_predicate(exc))
                ):
                    raise
                if attempt == attempts or monotonic() >= deadline():
                    raise PersistenceWriteTimeoutError(operation_name) from exc
        await asyncio.sleep(min(random.uniform(0, min(delay, delay_cap)), max(0, deadline() - monotonic())))
        delay = min(2 * delay, delay_cap)
