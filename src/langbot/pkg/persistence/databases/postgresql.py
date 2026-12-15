from __future__ import annotations

import asyncio
import contextvars
from contextlib import asynccontextmanager, contextmanager

import sqlalchemy
import sqlalchemy.ext.asyncio as sqlalchemy_asyncio

from ...utils import perf
from .. import alembic_runner, database, perf_events
from ..postgresql_url import normalize_asyncpg_url


MAX_POOL_CONNECTIONS = 100
MAX_POOL_TIMEOUT_SECONDS = 300
MAX_POOL_RECYCLE_SECONDS = 86_400
MAX_STATEMENT_TIMEOUT_MS = 300_000
MAX_LOCK_TIMEOUT_MS = 60_000
MAX_IDLE_TRANSACTION_TIMEOUT_MS = 300_000


def _ping_asyncpg(connection, _record, _proxy):
    """Probe a pooled connection in one simple query before the tenant transaction."""
    try:
        # No parameters or prepared statement. The asyncpg dialect's normal
        # ping needs BEGIN, a probe and ROLLBACK for transaction poolers.
        with perf.span('db.ping'):
            connection.run_async(lambda driver: driver.execute('SELECT 1'))
    except Exception as exc:
        if connection.driver_connection.is_closed():
            raise sqlalchemy.exc.InvalidatePoolError('PostgreSQL checkout disconnected') from exc
        raise


@database.manager_class('postgresql')
class PostgreSQLDatabaseManager(database.BaseDatabaseManager):
    """PostgreSQL database manager"""

    @staticmethod
    def _pool_integer(
        config: dict,
        name: str,
        default: int,
        *,
        minimum: int,
        maximum: int,
    ) -> int:
        value = config.get(name, default)
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            comparator = 'non-negative' if minimum == 0 else 'positive'
            raise ValueError(f'database.postgresql.{name} must be a {comparator} integer no greater than {maximum}')
        return value

    async def initialize(self) -> None:
        self._pool_timeouts_total = 0
        postgresql_config = self.ap.instance_config.data.get('database', {}).get('postgresql', {})
        if not isinstance(postgresql_config, dict):
            raise ValueError('database.postgresql must be an object')
        if self.url_override is not None:
            engine_url = self.url_override
        else:
            explicit_url = postgresql_config.get('url')
            if explicit_url:
                if not isinstance(explicit_url, str):
                    raise ValueError('database.postgresql.url must be a string')
                try:
                    engine_url = sqlalchemy.engine.make_url(explicit_url)
                except Exception:
                    raise ValueError('database.postgresql.url is invalid') from None
                try:
                    engine_url = normalize_asyncpg_url(engine_url)
                except ValueError:
                    raise ValueError('database.postgresql.url must use valid PostgreSQL asyncpg options') from None
            else:
                engine_url = sqlalchemy.URL.create(
                    'postgresql+asyncpg',
                    username=postgresql_config.get('user', 'postgres'),
                    password=postgresql_config.get('password', 'postgres'),
                    host=postgresql_config.get('host', '127.0.0.1'),
                    port=postgresql_config.get('port', 5432),
                    database=postgresql_config.get('database', 'postgres'),
                )
        # Keep the same 20-connection ceiling, but reuse burst connections in OSS.
        # A partial operator override retains the historical default for its peer.
        warm_pool = self.persistence_mode == 'oss_compat' and not {'pool_size', 'max_overflow'}.intersection(
            postgresql_config
        )
        self.pool_size = self._pool_integer(
            postgresql_config,
            'pool_size',
            20 if warm_pool else 10,
            minimum=1,
            maximum=MAX_POOL_CONNECTIONS,
        )
        self.max_overflow = self._pool_integer(
            postgresql_config,
            'max_overflow',
            0 if warm_pool else 10,
            minimum=0,
            maximum=MAX_POOL_CONNECTIONS,
        )
        if self.pool_size + self.max_overflow > MAX_POOL_CONNECTIONS:
            raise ValueError(f'database.postgresql pool_size + max_overflow must not exceed {MAX_POOL_CONNECTIONS}')
        self.pool_timeout_seconds = self._pool_integer(
            postgresql_config,
            'pool_timeout_seconds',
            30,
            minimum=1,
            maximum=MAX_POOL_TIMEOUT_SECONDS,
        )
        self.pool_recycle_seconds = self._pool_integer(
            postgresql_config,
            'pool_recycle_seconds',
            1800,
            minimum=1,
            maximum=MAX_POOL_RECYCLE_SECONDS,
        )
        connect_args = {}
        self.statement_timeout_ms = 0
        self.lock_timeout_ms = 0
        self.idle_transaction_timeout_ms = 0
        if self.persistence_mode == 'cloud_runtime':
            self.statement_timeout_ms = self._pool_integer(
                postgresql_config,
                'statement_timeout_ms',
                60_000,
                minimum=1,
                maximum=MAX_STATEMENT_TIMEOUT_MS,
            )
            self.lock_timeout_ms = self._pool_integer(
                postgresql_config,
                'lock_timeout_ms',
                5_000,
                minimum=1,
                maximum=MAX_LOCK_TIMEOUT_MS,
            )
            self.idle_transaction_timeout_ms = self._pool_integer(
                postgresql_config,
                'idle_in_transaction_session_timeout_ms',
                60_000,
                minimum=1,
                maximum=MAX_IDLE_TRANSACTION_TIMEOUT_MS,
            )
            connect_args = {
                'server_settings': {
                    'statement_timeout': str(self.statement_timeout_ms),
                    'lock_timeout': str(self.lock_timeout_ms),
                    'idle_in_transaction_session_timeout': str(self.idle_transaction_timeout_ms),
                }
            }
        simple_ping = self.persistence_mode == 'oss_compat' and engine_url.drivername == 'postgresql+asyncpg'
        self.engine = sqlalchemy_asyncio.create_async_engine(
            engine_url,
            pool_size=self.pool_size,
            max_overflow=self.max_overflow,
            pool_timeout=self.pool_timeout_seconds,
            pool_recycle=self.pool_recycle_seconds,
            pool_pre_ping=not simple_ping,
            **({'connect_args': connect_args} if connect_args else {}),
        )
        if simple_ping:
            self._read_checkout = contextvars.ContextVar('workspace_read_checkout', default=None)
            sqlalchemy.event.listen(self.engine.sync_engine, 'checkout', self._checkout_asyncpg)
        perf_events.install(self.engine)

    def _checkout_asyncpg(self, connection, record, proxy):
        owner = self._read_checkout.get()
        if owner is not None and owner is asyncio.current_task():
            # Use the mandatory transaction-local Workspace setup as the
            # probe for this checkout only. A second checkout still pings.
            self._read_checkout.set(None)
            if not connection.driver_connection.is_closed():
                return
        _ping_asyncpg(connection, record, proxy)

    @contextmanager
    def scope_probe(self):
        """Only for independent OSS reads which set the Workspace before any business SQL."""
        if self.max_overflow or not hasattr(self, '_read_checkout'):
            yield False
            return
        token = self._read_checkout.set(asyncio.current_task())
        try:
            yield True
        finally:
            self._read_checkout.reset(token)

    @asynccontextmanager
    async def ledger_transaction(self):
        """Independent OSS read with a mandatory Workspace-setting begin hook."""
        with self.scope_probe() as enabled:
            conn = await self.engine.connect() if enabled else None
        if conn is None:
            async with self.engine.begin() as conn:
                yield conn
            return
        try:
            async with conn.begin():
                yield conn
        except BaseException:
            await asyncio.shield(conn.close())
            raise
        else:
            # After COMMIT an idle asyncpg connection needs no more wire
            # I/O. Return it in this task instead of scheduling a close task.
            await conn.close()

    def resource_stats(self) -> dict[str, int]:
        """Return aggregate pool gauges without exposing connection details."""

        pool = self.engine.pool

        def read(name: str) -> int:
            method = getattr(pool, name, None)
            if not callable(method):
                return 0
            try:
                return int(method())
            except Exception:
                return 0

        return {
            'configured_size': self.pool_size,
            'configured_max_overflow': self.max_overflow,
            'configured_capacity': self.pool_size + self.max_overflow,
            'statement_timeout_ms': self.statement_timeout_ms,
            'lock_timeout_ms': self.lock_timeout_ms,
            'idle_in_transaction_session_timeout_ms': self.idle_transaction_timeout_ms,
            'timeouts_total': self._pool_timeouts_total,
            'checked_in': read('checkedin'),
            'checked_out': read('checkedout'),
            'overflow': max(read('overflow'), 0),
        }

    def record_pool_timeout(self) -> None:
        self._pool_timeouts_total += 1

    async def upgrade_schema(self, manager, *, release_bootstrap: bool) -> None:
        from ..mgr import PersistenceMode

        current_revision = await alembic_runner.get_alembic_current(self.engine)
        head_revision = alembic_runner.get_alembic_head()

        if release_bootstrap:
            # Base.metadata represents the complete 0010 schema. An empty
            # Cloud database has no legacy data to transform and must not
            # run 0009's OSS singleton Workspace bootstrap.
            if current_revision is not None:
                raise RuntimeError('Empty PostgreSQL release bootstrap unexpectedly has an Alembic revision')
            await alembic_runner.run_alembic_stamp(self.engine, alembic_runner.RESOURCE_SCOPE_ALEMBIC_REVISION)
        elif current_revision != head_revision:
            # A legacy database may not contain tenant tables introduced
            # by a newer release. Upgrade the account/resource contract,
            # then create deferred tables before the RLS migration runs.
            await manager._run_alembic_migrations(alembic_runner.RESOURCE_SCOPE_ALEMBIC_REVISION)
            await manager.create_tables()

        await manager._run_alembic_migrations()
        await manager._validate_postgres_tenant_schema(validate_runtime_role=False)

        if manager.mode == PersistenceMode.OSS_COMPAT:
            await manager._install_oss_postgres_tenant_scope()
