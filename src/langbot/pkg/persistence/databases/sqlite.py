from __future__ import annotations

import asyncio
import contextvars

import sqlalchemy
import sqlalchemy.ext.asyncio as sqlalchemy_asyncio
from sqlalchemy.util.concurrency import greenlet_spawn

from .. import alembic_runner, database, perf_events, sqlite_migration_backup, sqlite_reclamation, sqlite_startup
from ..tenant_uow import is_sqlite_uow_commit
from ..write_admission import enable_sqlite_write_queue, enable_sqlite_write_timing


_PRE_WORKSPACE_ALEMBIC_REVISIONS = {
    '0001_baseline',
    '0002_sample',
    '0003_add_rerank_models',
    '0004_add_mcp_readme',
    '0005_add_llm_context_length',
    '0006_normalize_mcp_remote_mode',
    '0007_add_bot_admins',
    '0008_mcp_resource_prefs',
}
_WORKSPACE_ALEMBIC_REVISION = '0009_workspace_tenancy'

WAL_RETAIN_BYTES = 64 * 1024 * 1024
BUSY_TIMEOUT_MS = 30_000
# Preserve the default queue's concurrency ceiling (5 pooled + 10 overflow).
SQLITE_CONNECTION_LIMIT = 15
SQLITE_STEADY_CONNECTIONS = 5
SQLITE_BURST_IDLE_SECONDS = 30.0


def _release_idle_burst(engine: sqlalchemy_asyncio.AsyncEngine, draining: set[asyncio.Task]) -> None:
    """Let consecutive bursts reuse their workers, then release a quiescent file pool."""
    pending: asyncio.Task | None = None
    last_parallel = 0.0

    async def retire(pool) -> None:
        loop = asyncio.get_running_loop()
        delay = SQLITE_BURST_IDLE_SECONDS
        while True:
            await asyncio.sleep(delay)
            if pool is not engine.pool:
                return
            delay = last_parallel + SQLITE_BURST_IDLE_SECONDS - loop.time()
            if delay > 0:
                continue
            if pool.checkedout():
                delay = min(1.0, SQLITE_BURST_IDLE_SECONDS)
                continue
            # Swap synchronously before closing any driver. Closing aiosqlite
            # connections yields, and new checkouts must use the new pool.
            task = asyncio.current_task()
            draining.add(task)
            try:
                engine.sync_engine.dispose(close=False)
                await greenlet_spawn(pool.dispose)
            finally:
                draining.discard(task)
            return

    @sqlalchemy.event.listens_for(engine.sync_engine, 'checkin')
    def returned(connection, record):
        nonlocal pending, last_parallel
        pool = engine.pool
        # The returning checkout is still counted here. Serial maintenance
        # reads should neither start a timer nor keep a burst pool alive.
        count = pool.checkedout()
        if connection is None or count <= 1 or (pending is None and count <= SQLITE_STEADY_CONNECTIONS):
            return
        loop = asyncio.get_running_loop()
        last_parallel = loop.time()
        if pending is None:
            # Timers must not retain the request's tenant or transaction.
            pending = loop.create_task(retire(pool), name='sqlite-burst-retirement', context=contextvars.Context())

    @sqlalchemy.event.listens_for(engine.sync_engine, 'engine_disposed')
    def reset(_engine):
        nonlocal pending
        if pending is not None and pending is not asyncio.current_task():
            pending.cancel()
        pending = None


def _configure_connection(dbapi_connection, _connection_record):
    # This limit applies when a WAL resets, not while a transaction or reader
    # still needs its frames. Keep SQLite's automatic checkpoint policy.
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f'PRAGMA busy_timeout={BUSY_TIMEOUT_MS}')
        cursor.execute(f'PRAGMA journal_size_limit={WAL_RETAIN_BYTES}')
    finally:
        cursor.close()


def _enable_foreign_keys(dbapi_connection, _connection_record):
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute('PRAGMA foreign_keys=ON')
    finally:
        cursor.close()


def _reset_sqlite_connection(dbapi_connection, _connection_record, state):
    # After COMMIT a second aiosqlite rollback is a no-op, but it yields while
    # returning the checkout. A disconnect there invalidates a clean connection.
    if not state.asyncio_safe or state.transaction_was_reset:
        return
    # For other checkouts, including the raw driver, rollback also drains
    # queued work that may not have started a transaction yet.
    if is_sqlite_uow_commit(dbapi_connection) and not dbapi_connection.driver_connection.in_transaction:
        return
    dbapi_connection.rollback()


@database.manager_class('sqlite')
class SQLiteDatabaseManager(database.BaseDatabaseManager):
    """SQLite database manager"""

    async def initialize(self) -> None:
        config = self.ap.instance_config.data.get('database', {}).get('sqlite', {})
        db_file_path = config.get('path', 'data/langbot.db')
        engine_url = sqlalchemy.engine.make_url(f'sqlite+aiosqlite:///{db_file_path}')
        # Each aiosqlite connection owns a thread. Repeatedly discarding overflow
        # workers leaves their freed pages resident in allocator arenas. Reuse
        # the most recently returned connections and their SQLite page caches.
        options = {}
        if issubclass(engine_url.get_dialect().get_pool_class(engine_url), sqlalchemy.pool.QueuePool):
            options = {'pool_size': SQLITE_CONNECTION_LIMIT, 'max_overflow': 0, 'pool_use_lifo': True}
        self.engine = sqlalchemy_asyncio.create_async_engine(engine_url, pool_reset_on_return=None, **options)
        self._draining: set[asyncio.Task] = set()
        sqlalchemy.event.listen(self.engine.sync_engine, 'reset', _reset_sqlite_connection)
        perf_events.install(self.engine)
        mode = config.get('experimental_write_queue', 'split')
        if mode == 'split':
            enable_sqlite_write_queue(self.engine, separate_status=True)
        elif mode is True or mode == 'artifact_ledger':
            enable_sqlite_write_queue(self.engine, monitoring=mode is True)
        if config.get('experimental_write_timing') is True:
            enable_sqlite_write_timing(self.engine)
        sqlalchemy.event.listen(self.engine.sync_engine, 'connect', _configure_connection)
        # Reader transactions must not block independent plugin callback commits.
        # Configure the persistent journal before serving requests, not per write.
        async with self.engine.connect() as connection:
            # Fresh files can adopt the format without rebuilding existing data.
            await connection.execute(sqlalchemy.text('PRAGMA auto_vacuum=INCREMENTAL'))
            journal = await connection.execute(sqlalchemy.text('PRAGMA journal_mode=WAL'))
            await connection.commit()
        # A shared in-memory URI may also use QueuePool. Closing its last
        # connection would destroy the database. Check the actual journal.
        self.pooled_wal = journal.scalar_one() == 'wal' and isinstance(self.engine.pool, sqlalchemy.pool.QueuePool)
        if self.pooled_wal:
            _release_idle_burst(self.engine, self._draining)

    async def shutdown(self) -> None:
        await self.engine.dispose()
        if self._draining:
            # Cancellation of the caller must not abandon a detached pool.
            await asyncio.shield(asyncio.gather(*self._draining))

    async def upgrade_schema(self, manager, *, release_bootstrap: bool) -> None:
        current_revision = await alembic_runner.get_alembic_current(self.engine)
        if (
            current_revision is None
            or current_revision in _PRE_WORKSPACE_ALEMBIC_REVISIONS
            or current_revision == _WORKSPACE_ALEMBIC_REVISION
        ):
            await manager._run_alembic_migrations(alembic_runner.RESOURCE_SCOPE_ALEMBIC_REVISION)
            # Deferred parent tables must exist before later migrations
            # create dependent tables such as session summary receipts.
            await manager.create_tables()
        await manager._run_alembic_migrations()

        # SQLite keeps the historical post-migration create_all pass. New
        # tenant tables are deferred until the Workspace/account schema is
        # compatible with their foreign keys.
        await manager.create_tables()
        async with self.engine.begin() as connection:
            manager.knowledge_full_text_available = await connection.run_sync(
                alembic_runner.ensure_sqlite_knowledge_fts
            )

    async def checkpoint_after_migration(self) -> None:
        self.ap.logger.info('Completing SQLite startup WAL checkpoint before starting producers...')
        await sqlite_startup.checkpoint_after_migration(self.engine)
        self.ap.logger.info('SQLite startup WAL checkpoint completed.')

    def enable_foreign_keys(self) -> None:
        engine = self.engine.sync_engine
        if not sqlalchemy.event.contains(engine, 'connect', _enable_foreign_keys):
            sqlalchemy.event.listen(engine, 'connect', _enable_foreign_keys)

    async def enable_foreign_keys_after_migration(self) -> None:
        await self.engine.dispose()
        self.enable_foreign_keys()
        await self.engine.dispose()

    async def reclaim_storage(self) -> None:
        await sqlite_reclamation.reclaim_free_pages(self.engine)

    async def prepare_migration(self, current_rev: str, target_revision: str) -> None:
        engine = self.engine
        if current_rev in _PRE_WORKSPACE_ALEMBIC_REVISIONS:
            await self.run_verified_migration(
                source_revision=current_rev,
                target_revision=_WORKSPACE_ALEMBIC_REVISION,
            )
            current_rev = await alembic_runner.get_alembic_current(engine)
        if current_rev == _WORKSPACE_ALEMBIC_REVISION:
            await self.run_verified_migration(
                source_revision=current_rev,
                target_revision=alembic_runner.RESOURCE_SCOPE_ALEMBIC_REVISION,
            )

        current_rev = await alembic_runner.get_alembic_current(engine)
        conversion = '0042_sqlite_incremental_vacuum'
        if conversion in alembic_runner.pending_revisions(current_rev, target_revision):
            await alembic_runner.run_alembic_upgrade(engine, '0041_resource_urls')
            async with engine.connect() as connection:
                vacuum_mode = (await connection.exec_driver_sql('PRAGMA auto_vacuum')).scalar_one()
            if vacuum_mode == 0:
                await self.run_verified_migration(
                    source_revision='0041_resource_urls',
                    target_revision=conversion,
                )
            else:
                await alembic_runner.run_alembic_upgrade(engine, conversion)

    async def run_verified_migration(
        self,
        *,
        source_revision: str,
        target_revision: str,
    ) -> None:
        engine = self.engine

        backup = await sqlite_migration_backup.create_verified_backup(
            engine,
            source_revision=source_revision,
            target_revision=target_revision,
        )
        self.ap.logger.info(f'Created verified SQLite migration backup {backup.backup_path} before {target_revision}.')
        try:
            await alembic_runner.run_alembic_upgrade(engine, target_revision)
            completed_revision = await alembic_runner.get_alembic_current(engine)
            if completed_revision != target_revision:
                raise RuntimeError(f'Alembic stopped at {completed_revision!r}, expected {target_revision!r}')
            await sqlite_migration_backup.mark_migration_succeeded(
                backup,
                completed_revision=completed_revision,
            )
        except BaseException:
            await sqlite_migration_backup.restore_verified_backup(engine, backup)
            restored_revision = await alembic_runner.get_alembic_current(engine)
            if restored_revision != source_revision:
                raise RuntimeError(
                    f'SQLite migration recovery restored revision {restored_revision!r}, expected {source_revision!r}'
                )
            self.ap.logger.error(
                f'SQLite migration to {target_revision} failed; restored verified backup '
                f'{backup.backup_path} at revision {source_revision}.'
            )
            raise
