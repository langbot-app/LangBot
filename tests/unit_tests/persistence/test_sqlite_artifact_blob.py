import asyncio
import hashlib
import io
import threading

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.content import ContentObject
from langbot.pkg.persistence.sqlite_artifact_blob import ARTIFACT_UPLOAD_CHUNK_BYTES, insert_sqlite_artifact_content
from langbot.pkg.persistence.write_admission import enable_sqlite_write_queue, write_slot
from langbot.pkg.persistence.tenant_uow import (
    PersistenceScope,
    TenantScopeRequiredError,
    TenantUnitOfWork,
    TransactionRollbackOnlyError,
)


@pytest.fixture
async def engine(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "artifacts.db"}')
    tables = sa.MetaData()
    sa.Table('workspaces', tables, sa.Column('uuid', sa.String(36), primary_key=True))
    ContentObject.__table__.to_metadata(tables)
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql('PRAGMA journal_mode=WAL')
            await conn.run_sync(tables.create_all)
        yield engine
    finally:
        await engine.dispose()


def upload_args(payload, stream):
    return dict(
        ref='ct1_test',
        artifact_id='art_test',
        size=len(payload),
        digest=hashlib.sha256(payload).hexdigest(),
        stream=stream,
    )


async def stored_values(engine):
    async with engine.connect() as reader:
        return (await reader.execute(sa.select(ContentObject.value))).scalars().all()


@pytest.mark.parametrize('payload', [b'', b'original'])
async def test_reservation_only_fills_new_workspace_content(engine, payload):
    async with TenantUnitOfWork(engine, 'workspace-a') as uow:
        await uow.insert_sqlite_artifact_content(**upload_args(payload, io.BytesIO(payload)))
    async with TenantUnitOfWork(engine, 'workspace-a') as uow:
        # A replay never opens the committed BLOB or consumes the second stream.
        await uow.insert_sqlite_artifact_content(**upload_args(payload, io.BytesIO(b'other bytes')))
    with pytest.raises(sa.exc.NoResultFound):
        async with TenantUnitOfWork(engine, 'workspace-b') as uow:
            await uow.insert_sqlite_artifact_content(**upload_args(payload, io.BytesIO(payload)))
    with pytest.raises(TenantScopeRequiredError):
        async with TenantUnitOfWork(engine, scope=PersistenceScope.account('user')) as uow:
            await uow.insert_sqlite_artifact_content(**upload_args(payload, io.BytesIO(payload)))
    assert await stored_values(engine) == [payload]


@pytest.mark.parametrize('second_pass', [b'shor', b'longer'])
async def test_changed_spool_size_rolls_back_even_if_caller_catches_error(engine, second_pass):
    with pytest.raises(TransactionRollbackOnlyError):
        async with TenantUnitOfWork(engine, 'workspace-a') as uow:
            with pytest.raises(ValueError):
                await uow.insert_sqlite_artifact_content(**upload_args(b'bytes', io.BytesIO(second_pass)))
    assert await stored_values(engine) == []


async def test_cancelled_copy_drains_worker_rolls_back_and_allows_retry(engine):
    payload = b'a' * (9 * ARTIFACT_UPLOAD_CHUNK_BYTES)
    entered = threading.Event()
    release = threading.Event()

    class PausedUpload(io.BytesIO):
        def read(self, size):
            assert size == ARTIFACT_UPLOAD_CHUNK_BYTES
            if self.tell() == ARTIFACT_UPLOAD_CHUNK_BYTES:
                entered.set()
                assert release.wait(timeout=10)
            return super().read(size)

    stream = PausedUpload(payload)

    async def upload():
        with stream:
            async with TenantUnitOfWork(engine, 'workspace-a') as uow:
                await uow.insert_sqlite_artifact_content(**upload_args(payload, stream))

    task = asyncio.create_task(upload())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert await stored_values(engine) == []
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not stream.closed
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    assert stream.closed
    assert await stored_values(engine) == []
    async with TenantUnitOfWork(engine, 'workspace-a') as uow:
        await uow.insert_sqlite_artifact_content(**upload_args(payload, io.BytesIO(payload)))
    assert await stored_values(engine) == [payload]


@pytest.mark.parametrize(('cache_setting', 'short'), [(128, False), (-2000, True), (-24576, False)])
async def test_large_blob_restores_pool_cache_on_success_and_error(engine, cache_setting, short):
    payload = bytes(9 * ARTIFACT_UPLOAD_CHUNK_BYTES)
    async with engine.connect() as conn:
        await conn.exec_driver_sql(f'PRAGMA main.cache_size={cache_setting}')
        stream = io.BytesIO(b'' if short else payload)
        args = upload_args(payload, stream)
        if short:
            with pytest.raises(ValueError, match='ended before'):
                await insert_sqlite_artifact_content(conn, 'workspace-a', **args)
            await conn.rollback()
        else:
            await insert_sqlite_artifact_content(conn, 'workspace-a', **args)
            await conn.commit()
    async with engine.connect() as reused:
        assert (await reused.exec_driver_sql('PRAGMA main.cache_size')).scalar_one() == cache_setting
    assert await stored_values(engine) == ([] if short else [payload])


async def test_large_uploads_share_writer_but_keep_existing_queue_policy(engine):
    first = write_slot(engine, 'artifact.upload')
    assert write_slot(engine, 'artifact.upload') is first
    async with first, write_slot(engine, 'ledger'):
        waiter = asyncio.create_task(first.acquire())
        await asyncio.sleep(0)
        assert not waiter.done()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    async with write_slot(engine, 'artifact.upload'):
        assert first.locked()
    enable_sqlite_write_queue(engine)
    assert write_slot(engine, 'artifact.upload') is write_slot(engine, 'ledger')
