from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from hypothesis import example, given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.persistence import sqlite_reclamation as reclamation


def populate(db, page_size, discarded):
    db.execute(f'PRAGMA page_size={page_size}')
    db.execute('PRAGMA auto_vacuum=INCREMENTAL')
    assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
    db.execute('CREATE TABLE records (id INTEGER PRIMARY KEY, payload BLOB)')
    db.execute('INSERT INTO records VALUES (1, ?)', (b'keep',))
    db.executemany('INSERT INTO records(payload) VALUES (zeroblob(?))', [(page_size * 2,)] * discarded)
    db.execute('DELETE FROM records WHERE id > 1')
    db.commit()


@example(1024, 0)
@example(4096, 1)
@given(st.sampled_from([1024, 2048, 4096, 8192]), st.integers(min_value=0, max_value=24))
@scaled_settings(max_examples=12, deadline=None)
async def test_free_pages_reclaimed_without_changing_live_rows(page_size, discarded):
    with TemporaryDirectory() as temp, pytest.MonkeyPatch.context() as patch:
        patch.setattr(reclamation, 'PAUSE_SECONDS', 0)
        path = Path(temp) / 'records.db'
        engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
        try:
            with closing(sqlite3.connect(path)) as db:
                populate(db, page_size, discarded)
                before = db.execute('PRAGMA page_count').fetchone()[0]
                free = db.execute('PRAGMA freelist_count').fetchone()[0]
                assert (free > 0) == (discarded > 0)
                await reclamation.reclaim_free_pages(engine)
                assert db.execute('PRAGMA freelist_count').fetchone() == (0,)
                after = db.execute('PRAGMA page_count').fetchone()[0]
                assert after <= before - free
                await reclamation.reclaim_free_pages(engine)
                assert db.execute('PRAGMA page_count').fetchone() == (after,)
                assert db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone() == (0, 0, 0)
                assert path.stat().st_size == after * page_size
            with closing(sqlite3.connect(path)) as reopened:
                assert reopened.execute('SELECT * FROM records').fetchall() == [(1, b'keep')]
                assert reopened.execute('PRAGMA integrity_check').fetchone() == ('ok',)
        finally:
            await engine.dispose()


async def test_writer_backoff_and_reader_snapshot_survive_reclamation(tmp_path, monkeypatch):
    path = tmp_path / 'concurrent.db'
    engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
    monkeypatch.setattr(reclamation, 'PAUSE_SECONDS', 0)
    try:
        with closing(sqlite3.connect(path)) as reader, closing(sqlite3.connect(path)) as writer:
            populate(writer, 4096, 16)
            reader.execute('BEGIN')
            assert reader.execute('SELECT payload FROM records').fetchone() == (b'keep',)
            before = writer.execute('PRAGMA freelist_count').fetchone()[0]
            writer.execute('UPDATE records SET payload=?', (b'updated',))
            await reclamation.reclaim_free_pages(engine)
            assert writer.execute('PRAGMA freelist_count').fetchone() == (before,)
            writer.commit()
            await reclamation.reclaim_free_pages(engine)
            assert writer.execute('PRAGMA freelist_count').fetchone() == (0,)
            assert reader.execute('SELECT payload FROM records').fetchone() == (b'keep',)
            reader.commit()
            assert reader.execute('SELECT payload FROM records').fetchone() == (b'updated',)
            assert writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone() == (0, 0, 0)
            assert writer.execute('PRAGMA integrity_check').fetchone() == ('ok',)
    finally:
        await engine.dispose()


async def test_failed_round_restores_pooled_timeout_and_can_retry(tmp_path, monkeypatch):
    path = tmp_path / 'recover.db'
    engine = create_async_engine(f'sqlite+aiosqlite:///{path}', pool_size=1, max_overflow=0)
    monkeypatch.setattr(reclamation, 'PAUSE_SECONDS', 0)
    try:
        with closing(sqlite3.connect(path)) as db:
            populate(db, 4096, 24)
            free_before = db.execute('PRAGMA freelist_count').fetchone()[0]
            async with engine.connect() as conn:
                await conn.exec_driver_sql('PRAGMA busy_timeout=731')

            def fail_after_first_batch(conn, cursor, statement, parameters, context, executemany):
                if statement == 'PRAGMA freelist_count' and db.execute(statement).fetchone()[0] < free_before:
                    raise RuntimeError('interrupted after committed batch')

            sa.event.listen(engine.sync_engine, 'before_cursor_execute', fail_after_first_batch)
            with pytest.raises(RuntimeError, match='after committed batch'):
                await reclamation.reclaim_free_pages(engine)
            sa.event.remove(engine.sync_engine, 'before_cursor_execute', fail_after_first_batch)
            assert 0 < db.execute('PRAGMA freelist_count').fetchone()[0] < free_before
            async with engine.connect() as conn:
                assert (await conn.exec_driver_sql('PRAGMA busy_timeout')).scalar_one() == 731
            await reclamation.reclaim_free_pages(engine)
            assert db.execute('PRAGMA freelist_count').fetchone() == (0,)
            assert db.execute('SELECT * FROM records').fetchall() == [(1, b'keep')]
            assert db.execute('PRAGMA integrity_check').fetchone() == ('ok',)
    finally:
        await engine.dispose()
