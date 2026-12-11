"""File-backed SQLite skew probes using production write admission and transactions."""

import asyncio
from time import perf_counter

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.persistence.write_admission import enable_sqlite_write_queue, run_write_transaction, write_slot


async def test_hot_session_bursts_preserve_writes_and_bound_tasks(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/skew.db', pool_size=4, max_overflow=0)
    enable_sqlite_write_queue(engine)
    queue = engine.sync_engine.get_execution_options()['langbot_sqlite_write_queue']
    baseline = set(asyncio.all_tasks())
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(
                'CREATE TABLE counters (workspace TEXT, session TEXT, n INT, PRIMARY KEY(workspace,session))'
            )
            await conn.exec_driver_sql('CREATE TABLE receipts (id INT PRIMARY KEY, workspace TEXT, session TEXT)')
            for session in ('hot', 'cold'):
                await conn.execute(text('INSERT INTO counters VALUES (:w,:s,0)'), {'w': 'workspace-a', 's': session})

        async def burst(count, offset):
            entered = 0
            all_started = asyncio.Event()
            latencies = []
            peak = 0

            async def writer(index):
                nonlocal entered, peak
                start = perf_counter()
                entered += 1
                if entered == count:
                    all_started.set()
                session_id = 'cold' if index % 16 == 0 else 'hot'

                async def update(session):
                    nonlocal peak
                    peak = max(peak, len(set(asyncio.all_tasks()) - baseline))
                    values = {'w': 'workspace-a', 's': session_id, 'id': offset + index}
                    await session.execute(text('INSERT INTO receipts VALUES (:id,:w,:s)'), values)
                    await session.execute(text('UPDATE counters SET n=n+1 WHERE workspace=:w AND session=:s'), values)

                await run_write_transaction(engine, update, budget_seconds=8)
                latencies.append(perf_counter() - start)

            started = perf_counter()
            tasks = []
            try:
                async with write_slot(engine):
                    tasks = [asyncio.create_task(writer(i)) for i in range(count)]
                    await asyncio.wait_for(all_started.wait(), 2)
                    assert len(queue._waiters) == count
                    assert engine.pool.checkedout() == 0
                await asyncio.wait_for(asyncio.gather(*tasks), 10)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            assert peak <= count + 4
            assert max(latencies) < 8
            assert not queue.locked()
            assert not queue._waiters
            assert not (set(asyncio.all_tasks()) - baseline)
            return perf_counter() - started

        small = await burst(16, 0)
        large = await burst(64, 16)
        # Four times the writes: allow scheduler/filesystem jitter, reject runaway growth.
        assert large < max(2.0, small * 12)
        async with engine.connect() as conn:
            assert (await conn.execute(text('SELECT id FROM receipts ORDER BY id'))).scalars().all() == list(range(80))
            counts = dict((await conn.execute(text('SELECT session,n FROM counters'))).all())
            assert counts == {'hot': 75, 'cold': 5}
    finally:
        await engine.dispose()


async def test_cancelled_hot_key_waiters_drain_and_next_writer_progresses(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/cancel.db')
    enable_sqlite_write_queue(engine)
    queue = engine.sync_engine.get_execution_options()['langbot_sqlite_write_queue']
    tasks = []
    try:
        async with write_slot(engine):
            tasks = [
                asyncio.create_task(run_write_transaction(engine, lambda s: s.scalar(text('SELECT 1'))))
                for _ in range(32)
            ]
            # The lock owner prevents checkout while each producer reaches admission.
            for _ in range(100):
                if len(queue._waiters or ()) == 32:
                    break
                await asyncio.sleep(0)
            assert len(queue._waiters) == 32
            for task in tasks:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            assert all(isinstance(result, asyncio.CancelledError) for result in results)
            assert not queue._waiters
        assert await asyncio.wait_for(run_write_transaction(engine, lambda s: s.scalar(text('SELECT 42'))), 2) == 42
        assert not queue.locked()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await engine.dispose()
