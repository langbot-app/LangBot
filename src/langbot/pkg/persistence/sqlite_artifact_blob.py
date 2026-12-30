"""Fill a freshly reserved SQLite Artifact BLOB on its transaction's aiosqlite worker."""

import asyncio
import sqlite3
from typing import BinaryIO

import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ..entity.persistence.content import ContentObject


ARTIFACT_UPLOAD_CHUNK_BYTES = 256 * 1024
SQLITE_LARGE_UPLOAD_BYTES = 2 * 1024 * 1024
_PAGER_CACHE_KIB = 12 * 1024


def supports_incremental_blob(engine: AsyncEngine) -> bool:
    return (
        engine.dialect.name == 'sqlite'
        and engine.dialect.driver == 'aiosqlite'
        and engine.dialect.insert_returning
        and hasattr(sqlite3.Connection, 'blobopen')
    )


def _copy_blob(db: sqlite3.Connection, rowid: int, stream: BinaryIO) -> None:
    stream.seek(0)
    with db.blobopen('content_objects', 'value', rowid) as blob:
        while chunk := stream.read(ARTIFACT_UPLOAD_CHUNK_BYTES):
            blob.write(chunk)  # SQLite rejects any write past the reserved length.
        if blob.tell() != len(blob):
            raise ValueError('Artifact upload ended before its measured size')


async def insert_sqlite_artifact_content(
    connection: AsyncConnection, workspace: str, ref: str, artifact_id: str, size: int, digest: str, stream: BinaryIO
) -> None:
    # This narrow operation is the only caller allowed through the scoped session.
    # Never bind SQL expressions supplied as content metadata.
    if type(size) is not int or size < 0 or not all(type(s) is str for s in (workspace, ref, artifact_id, digest)):
        raise ValueError('Invalid SQLite Artifact metadata')
    # The usual 2 MiB pager cache already fits small uploads. For a large
    # zeroblob, keep its pages until filled instead of spilling zeros into WAL.
    cache_setting = None
    if size > SQLITE_LARGE_UPLOAD_BYTES:
        previous = (await connection.exec_driver_sql('PRAGMA main.cache_size')).scalar_one()
        if previous < 0:
            capacity = -previous * 1024
        else:
            page_size = (await connection.exec_driver_sql('PRAGMA main.page_size')).scalar_one()
            capacity = previous * page_size
        if capacity < _PAGER_CACHE_KIB * 1024:
            cache_setting = previous
    try:
        if cache_setting is not None:
            await connection.exec_driver_sql(f'PRAGMA main.cache_size = {-_PAGER_CACHE_KIB}')
        await _reserve_and_fill(connection, workspace, ref, artifact_id, size, digest, stream)
    finally:
        # A cancelled SQLite statement can invalidate the physical connection.
        # Restore a healthy connection before it goes back to the shared pool.
        if cache_setting is not None and not connection.invalidated:
            try:
                await connection.exec_driver_sql(f'PRAGMA main.cache_size = {cache_setting}')
            except BaseException:
                await connection.invalidate()
                raise


async def _reserve_and_fill(
    connection: AsyncConnection, workspace: str, ref: str, artifact_id: str, size: int, digest: str, stream: BinaryIO
) -> None:
    table = ContentObject.__table__
    rowid = (
        await connection.execute(
            insert(table)
            .values(
                workspace_uuid=workspace,
                ref=ref,
                owner_type='artifact',
                owner=artifact_id,
                key=artifact_id,
                public_media=False,
                public_key=None,
                backend='database',
                locator=None,
                size=size,
                digest=digest,
                value=sa.func.zeroblob(size),
            )
            .on_conflict_do_nothing(index_elements=[table.c.ref])
            .returning(sa.column('rowid'))
        )
    ).scalar_one_or_none()
    if rowid is None:
        # A retry can share the immutable object; never open an existing BLOB for writing.
        (
            await connection.execute(
                sa.select(table.c.ref).where(
                    table.c.workspace_uuid == workspace,
                    table.c.ref == ref,
                    table.c.owner_type == 'artifact',
                    table.c.owner == artifact_id,
                    table.c.key == artifact_id,
                    table.c.digest == digest,
                    table.c.size == size,
                    table.c.backend == 'database',
                )
            )
        ).scalar_one()
        return

    driver = (await connection.get_raw_connection()).driver_connection
    # aiosqlite has no public blobopen. Queue the whole bounded copy on its own
    # thread so the sqlite3.Blob never leaves the thread that owns the connection.
    worker = asyncio.create_task(driver._execute(_copy_blob, driver._conn, rowid, stream))
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError:
        # Cancellation of an asyncio future does not stop an aiosqlite worker.
        # Keep the spool and transaction alive until the worker has closed the BLOB.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        raise
