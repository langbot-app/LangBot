"""Read-only AgentRun evidence, shared by finite and repeating workloads."""

import asyncio
from collections.abc import Mapping
from contextlib import closing
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit


class UnresolvedRun(RuntimeError):
    """The request cannot yet be matched to one authoritative terminal run."""


def completed_run(connection, workspace, conversation, after_id, timeout):
    deadline = time.monotonic() + timeout
    while True:
        rows = connection.execute(
            'SELECT run_id, status, status_reason, finished_at FROM agent_run '
            'WHERE workspace_id=? AND conversation_id=? AND id>? ORDER BY id',
            (workspace, conversation, after_id),
        ).fetchall()
        if len(rows) > 1:
            raise UnresolvedRun('More than one AgentRun matches this request')
        if rows and (rows[0]['finished_at'] or rows[0]['status'] in {'completed', 'failed', 'timeout', 'cancelled'}):
            return dict(rows[0])
        if time.monotonic() >= deadline:
            raise UnresolvedRun('No unique terminal AgentRun before the observation deadline; not retried')
        time.sleep(0.1)


class DatabaseRow(Mapping):
    """Small sqlite3.Row-compatible view over an asyncpg Record."""

    def __init__(self, record):
        self._keys = tuple(record.keys())
        self._values = tuple(self._normalize(record[key]) for key in self._keys)

    @staticmethod
    def _normalize(value):
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        return value

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._values[key]
        try:
            return self._values[self._keys.index(key)]
        except ValueError:
            raise KeyError(key) from None

    def __iter__(self):
        return iter(self._keys)

    def __len__(self):
        return len(self._values)


class DatabaseCursor:
    def __init__(self, records, row_factory=None):
        self._records = tuple(DatabaseRow(record) for record in records)
        self.row_factory = row_factory
        self.description = (
            tuple((key, None, None, None, None, None, None) for key in self._records[0]._keys) if self._records else ()
        )

    def _row(self, record):
        if self.row_factory is sqlite3.Row:
            return record
        if callable(self.row_factory):
            return self.row_factory(self, record._values)
        return record

    def fetchall(self):
        return [self._row(record) for record in self._records]

    def fetchone(self):
        return self._row(self._records[0]) if self._records else None

    def __iter__(self):
        if callable(self.row_factory) and self.row_factory is not sqlite3.Row:
            return iter(tuple(self._row(row) for row in self._records))
        return iter(tuple(row._values for row in self._records))


class PostgreSQLReadonlyConnection:
    """Synchronous, read-only facade over the project's asyncpg dependency."""

    def __init__(self, dsn, *, timeout=5):
        self.row_factory = None
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._closed = False
        self._error = None

        def run_loop():
            asyncio.set_event_loop(self._loop)
            try:
                self._loop.run_until_complete(self._open(dsn, timeout))
            except Exception as exc:
                if self._error is None:
                    self._error = sqlite3.Error(f'PostgreSQL ledger connection failed: {exc}')
            self._ready.set()
            if self._error is None and not self._closed:
                self._loop.run_forever()
            if self._closed and not self._loop.is_closed():
                self._loop.close()

        self._thread = threading.Thread(target=run_loop, name='regression-pg-ledger', daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        if self._error is not None:
            self.close()
            raise self._error
        if not self._ready.is_set():
            self.close()
            raise TimeoutError('Timed out opening the PostgreSQL regression ledger')

    async def _open(self, dsn, timeout):
        try:
            import asyncpg

            parsed = _parse_postgresql_reference(dsn)
            connection = await asyncpg.connect(
                host=parsed['host'],
                port=parsed['port'],
                user=parsed['user'],
                password=parsed['password'],
                database=parsed['database'],
                timeout=timeout,
                server_settings={'default_transaction_read_only': 'on'},
                **({'ssl': parsed['ssl']} if parsed['ssl'] is not None else {}),
            )
            if self._closed:
                await connection.close()
            else:
                self._connection = connection
        except Exception as exc:
            self._error = sqlite3.Error(f'PostgreSQL ledger connection failed: {exc}')

    @staticmethod
    def _query(query, params):
        if query.strip().upper().startswith('PRAGMA '):
            return None
        if query.count('?') != len(params):
            raise ValueError('PostgreSQL ledger query parameter count does not match placeholders')
        index = iter(range(1, len(params) + 1))
        return re.sub(r'\?', lambda _match: '$' + str(next(index)), query)

    def execute(self, query, params=()):
        if self._closed:
            raise sqlite3.Error('PostgreSQL ledger connection is closed')
        params = tuple(params)
        converted = self._query(query, params)
        if converted is None:
            return DatabaseCursor((), self.row_factory)
        future = asyncio.run_coroutine_threadsafe(self._connection.fetch(converted, *params), self._loop)
        try:
            return DatabaseCursor(future.result(), self.row_factory)
        except Exception as exc:
            raise sqlite3.Error(f'PostgreSQL ledger query failed: {exc}') from exc

    def close(self):
        if self._closed:
            return
        self._closed = True
        if getattr(self, '_connection', None) is not None and self._loop.is_running():
            future = asyncio.run_coroutine_threadsafe(self._connection.close(), self._loop)
            try:
                future.result(timeout=5)
            except Exception:
                pass
        if self._thread.is_alive():
            try:
                self._loop.call_soon_threadsafe(self._loop.stop)
            except RuntimeError:
                pass
            self._thread.join(timeout=5)
        if not self._thread.is_alive() and not self._loop.is_closed():
            self._loop.close()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def _parse_postgresql_reference(value):
    if not isinstance(value, str) or not value:
        raise ValueError('PostgreSQL database URL must be a non-empty string')
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {'postgresql', 'postgresql+asyncpg'}:
            raise ValueError('database URL must use postgresql or postgresql+asyncpg')
        if parsed.fragment:
            raise ValueError('database URL contains an invalid fragment')
        if not parsed.path.startswith('/') or parsed.path.count('/') != 1:
            raise ValueError('database URL must contain exactly one database path segment')
        host = parsed.hostname
        user = unquote(parsed.username or '')
        password = unquote(parsed.password or '')
        database = unquote(parsed.path[1:])
        port = 5432 if parsed.port is None else parsed.port
        query = parse_qs(parsed.query, keep_blank_values=True)
        sslmode = query.get('sslmode', [None])[-1]
        ssl = query.get('ssl', [None])[-1]
        if sslmode is not None and ssl is not None and ssl != sslmode:
            raise ValueError('database URL cannot specify conflicting ssl and sslmode options')
    except (TypeError, ValueError) as exc:
        raise ValueError(f'Invalid PostgreSQL database URL: {exc}') from None
    if not host or not user or not database or '/' in database or any(character.isspace() for character in database):
        raise ValueError('PostgreSQL database URL must include host, user, and database')
    if not 1 <= port <= 65535:
        raise ValueError('PostgreSQL database URL port must be between 1 and 65535')
    return {
        'host': host,
        'port': port,
        'user': user,
        'password': password,
        'database': database,
        'ssl': sslmode or ssl,
    }


def is_postgresql_reference(value):
    try:
        return urlsplit(str(value)).scheme.lower() in {'postgresql', 'postgresql+asyncpg'}
    except ValueError:
        return False


def connect_readonly(path, *, timeout=5):
    """Open a SQLite file or PostgreSQL DSN without permitting writes."""
    explicit = str(path) if path is not None else ''
    environment = os.environ.get('LANGBOT_REGRESSION_DATABASE_URL', '')
    if '://' in explicit:
        if not is_postgresql_reference(explicit):
            raise ValueError('Explicit database URL must use postgresql or postgresql+asyncpg')
        reference = explicit
    elif environment:
        if not is_postgresql_reference(environment):
            raise ValueError('LANGBOT_REGRESSION_DATABASE_URL must use postgresql or postgresql+asyncpg')
        reference = environment
    else:
        reference = path
    if is_postgresql_reference(reference):
        return PostgreSQLReadonlyConnection(str(reference), timeout=timeout)
    path = Path(path).resolve()
    return sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=timeout)


def suite_ledger_reference(suite):
    """Resolve the backend-neutral ledger reference used by a running suite."""
    database_url = suite.profile.get('vars', {}).get('core_db_url')
    if database_url:
        return database_url
    return suite.path(suite.profile['smoke']['ledger_db'])


def high_water_mark(connection):
    return connection.execute('SELECT COALESCE(MAX(id),0) FROM agent_run').fetchone()[0]


def run_event_rows(connection, run_id, event_type=None):
    query = 'SELECT type, data_json FROM agent_run_event WHERE run_id=?'
    params = (run_id,)
    if event_type is not None:
        query += ' AND type=?'
        params += (event_type,)
    return connection.execute(query + ' ORDER BY sequence', params)


def ledger(suite):
    connection = connect_readonly(suite_ledger_reference(suite), timeout=min(5, suite.timeout(5)))
    connection.row_factory = sqlite3.Row
    return connection


def after_id(suite):
    with closing(ledger(suite)) as connection:
        return high_water_mark(connection)


def completed(suite, row, session_id, after, expected='completed'):
    with closing(ledger(suite)) as connection:
        run = completed_run(
            connection, suite.variables['workspace_uuid'], 'group_' + session_id, after, suite.timeout(20)
        )
    record_run(suite, row, run['run_id'], expected)
    return run


def record_run(suite, row, run_id, expected_status):
    """Register exact run ownership for the independent final ledger check."""
    if expected_status not in {'completed', 'failed', 'cancelled', 'timeout'}:
        raise ValueError('Expected Run status must be terminal')
    deadline = time.monotonic() + suite.timeout(30)
    with closing(connect_readonly(suite_ledger_reference(suite))) as connection:
        connection.row_factory = sqlite3.Row
        while True:
            run = connection.execute(
                'SELECT run_id, conversation_id, status, finished_at FROM agent_run '
                'WHERE workspace_id=? AND run_id=? AND id>?',
                (suite.variables['workspace_uuid'], run_id, row['after_id']),
            ).fetchone()
            if run and run['finished_at']:
                observed = dict(run)
                observed.update(expected_status=expected_status, after_id=row['after_id'])
                row.setdefault('scenario_runs', []).append(observed)
                if run['status'] != expected_status:
                    raise ValueError(f'Run ended as {run["status"]}; expected {expected_status}')
                return observed
            if time.monotonic() >= deadline:
                raise TimeoutError('Scenario Run did not reach a persisted terminal state')
            time.sleep(0.1)


def check_run(connection, run, case):
    if run['status'] != 'completed':
        raise ValueError(f'AgentRun {run["run_id"]} ended as {run["status"]}: {run["status_reason"]}')
    events = [(kind, json.loads(data or '{}')) for kind, data in run_event_rows(connection, run['run_id'])]
    if any(not isinstance(data, dict) for _kind, data in events):
        raise ValueError('AgentRun event payload must be an object')
    if not any(kind == 'run.completed' for kind, _data in events):
        raise ValueError('Completed AgentRun is missing its persisted run.completed event')
    checks = {'terminal_event': True}
    if expected := case.get('box_exec'):
        calls = [
            data.get('result', {})
            for kind, data in events
            if kind == 'tool.call.completed' and data.get('tool_name') == 'exec'
        ]
        if len(calls) != expected['count'] or any(
            not isinstance(item, dict)
            or item.get('backend') != expected['backend']
            or item.get('exit_code') != expected.get('exit_code', 0)
            or not isinstance(item.get('stdout'), str)
            or expected['stdout'] not in item['stdout']
            or ('stderr' in expected and expected['stderr'] not in str(item.get('stderr', '')))
            for item in calls
        ):
            raise ValueError('Box execution count/backend/exit code/output did not match the oracle')
        checks['box_exec'] = {'calls': len(calls), 'backend': expected['backend'], 'output_matched': True}
    return checks


def reconcile_runs(path, workspace, after_id, conversations, expected_ids, *, expected_statuses=None):
    """Catch delayed extra or nonterminal runs after request-level verification."""
    actual, unfinished = set(), []
    expected_statuses = expected_statuses or {}
    if set(expected_statuses) - set(expected_ids) or any(
        status not in {'completed', 'failed', 'cancelled', 'timeout'} for status in expected_statuses.values()
    ):
        raise ValueError('Expected statuses must name owned runs and terminal states')
    connection = connect_readonly(path)
    try:
        values = sorted(conversations)
        for start in range(0, len(values), 500):
            part = values[start : start + 500]
            query = (
                'SELECT run_id, status FROM agent_run WHERE workspace_id=? AND id>? '
                'AND conversation_id IN (' + ','.join('?' for _ in part) + ')'
            )
            for run_id, status in connection.execute(query, [workspace, after_id, *part]):
                actual.add(run_id)
                if status != expected_statuses.get(run_id, 'completed'):
                    unfinished.append(run_id)
    finally:
        connection.close()
    return {
        'matched': actual == set(expected_ids) and not unfinished,
        'expected_count': len(expected_ids),
        'actual_count': len(actual),
        'extra': sorted(actual - set(expected_ids)),
        'missing': sorted(set(expected_ids) - actual),
        'not_completed': unfinished,
    }


def scenario_run_rows(rows):
    executed = [row for row in rows if row.get('requires_runner') and 'after_id' in row]
    for row in rows:
        for run in row.get('scenario_runs', []):
            executed.append(
                {
                    'after_id': row['after_id'],
                    'conversation_id': run['conversation_id'],
                    'run': {'run_id': run['run_id']},
                    'expected_status': run['expected_status'],
                }
            )
    return executed


def reconcile_scenario_runs(suite, result, *, key='ledger'):
    """Recheck the originally observed conversations without expanding run ownership."""
    executed = scenario_run_rows(result.get('cases', []))
    if not executed:
        return
    try:
        result[key] = reconcile_runs(
            suite_ledger_reference(suite),
            suite.variables['workspace_uuid'],
            min(row['after_id'] for row in executed),
            {row['conversation_id'] for row in executed if 'conversation_id' in row},
            {row['run']['run_id'] for row in executed if 'run' in row},
            expected_statuses={
                row['run']['run_id']: row.get('expected_status', 'completed') for row in executed if 'run' in row
            },
        )
    except (OSError, sqlite3.Error) as exc:
        error = f'Scenario {key} evidence unavailable: {exc}'
        result['errors'].append(error)
        result.setdefault('incomplete', []).append(error)
        return
    if not result[key]['matched']:
        error = f'Scenario {key} found extra, missing or unexpected AgentRun states'
        result['errors'].append(error)
