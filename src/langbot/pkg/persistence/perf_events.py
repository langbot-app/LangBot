"""Optional client-side database timings. Never retain statements, values or driver errors."""

import asyncio

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from ..utils import perf


def _operation(statement: str) -> str:
    # A bounded prefix is enough for our tenant setup and common DML statements.
    words = statement[:80].lower().split(None, 2)
    verb = words[0] if words else ''
    if verb == 'select' and len(words) > 1 and words[1].startswith('set_config('):
        return 'set_config'
    return verb if verb in {'select', 'insert', 'update', 'delete', 'pragma'} else 'other'


def _before(conn, cursor, statement, parameters, context, many):
    started = perf.start()
    if started:
        context._langbot_sql_timer = (started, _operation(statement))


def _finish(context, outcome):
    timer = getattr(context, '_langbot_sql_timer', None)
    if timer:
        context._langbot_sql_timer = None
        started, operation = timer
        perf.record('db.sql', started, operation=operation, outcome=outcome)


def _after(conn, cursor, statement, parameters, context, many):
    _finish(context, 'ok')


def _error(error):
    # Pool errors and failures before cursor execution have no started SQL.
    outcome = 'cancelled' if isinstance(error.original_exception, asyncio.CancelledError) else 'error'
    _finish(error.execution_context, outcome)


def _checkout(connection, record, proxy):
    record.record_info['langbot_hold_start'] = perf.start()


def _checkin(connection, record):
    started = record.record_info.pop('langbot_hold_start', 0)
    if started:
        perf.record('db.connection_hold', started, outcome='error' if connection is None else 'ok')


def install(engine: AsyncEngine) -> None:
    """Install after checkout probes so hold time excludes the pre-transaction ping."""
    if not perf.enabled():
        return
    target = engine.sync_engine
    event.listen(target, 'before_cursor_execute', _before)
    event.listen(target, 'after_cursor_execute', _after)
    event.listen(target, 'handle_error', _error)
    event.listen(target, 'checkout', _checkout)
    event.listen(target, 'checkin', _checkin)
