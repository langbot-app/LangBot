"""Overdue knowledge sources must not starve later uploads on repeated bounded cleanup."""

import datetime
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.maintenance import MaintenanceService
from langbot.pkg.entity.persistence import monitoring
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.bstorage import BinaryStorage
from langbot.pkg.entity.persistence.content import ContentObject
from langbot.pkg.entity.persistence.rag import File
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.storage.mgr import StorageMgr
from langbot.pkg.storage.providers.localstorage import LocalStorageProvider
from langbot.pkg.storage.providers.s3storage import S3StorageProvider

CTX = ExecutionContext('instance', '00000000-0000-0000-0000-00000000000a', 1)


class Bucket:
    def __init__(self, keys):
        self.keys = set(keys)

    def get_paginator(self, operation):
        return self

    def paginate(self, *, Bucket, Prefix, StartAfter=''):
        for key in sorted(self.keys):
            if key.startswith(Prefix) and key > StartAfter:
                yield {'Contents': [{'Key': key, 'LastModified': datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC)}]}

    def delete_object(self, *, Bucket, Key):
        self.keys.remove(Key)


@pytest.mark.asyncio
@pytest.mark.parametrize('backend', ['local', 's3'])
async def test_held_ingestion_does_not_block_future_cleanup(tmp_path, monkeypatch, backend):
    monkeypatch.chdir(tmp_path)
    app = SimpleNamespace(
        logger=logging.getLogger(__name__),
        instance_config=SimpleNamespace(data={'storage': {'cleanup': {'max_files_per_run': 1}}}),
    )
    app.storage_mgr = StorageMgr(app)
    app.storage_mgr.media_cache = None
    keys = {
        StorageMgr.scoped_object_key(CTX, owner_type='upload_document', owner='user', key=name)
        for name in ('first.txt', 'second.txt')
    }
    if backend == 'local':
        provider = LocalStorageProvider(app)
        for key in keys:
            await provider.save(key, b'document')
            os.utime(Path('data/storage') / key, (0, 0))

        def remaining():
            return {key for key in keys if (Path('data/storage') / key).is_file()}
    else:
        provider = S3StorageProvider(app)
        bucket = Bucket(keys)
        provider.s3_client, provider.bucket_name = bucket, 'test'

        def remaining():
            return bucket.keys

    app.storage_mgr.storage_provider = provider
    engine = create_async_engine('sqlite+aiosqlite://')
    app.persistence_mgr = PersistenceManager(app)
    app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    service = MaintenanceService(app)

    async def preview():
        report = await service.get_storage_analysis(CTX)
        return [item['key'] for item in report['cleanup_candidates']['uploaded_files']]

    models = (
        File,
        BinaryStorage,
        Artifact,
        ArtifactReference,
        ContentObject,
        monitoring.MonitoringMessage,
        monitoring.MonitoringLLMCall,
        monitoring.MonitoringToolCall,
        monitoring.MonitoringEmbeddingCall,
        monitoring.MonitoringError,
        monitoring.MonitoringSession,
        monitoring.MonitoringFeedback,
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[m.__table__ for m in models])
        # Start with whichever object this backend enumerates first.
        (held,) = await preview()
        (eligible,) = keys - {held}
        db = app.persistence_mgr
        await db.execute_async(
            sa.insert(File).values(
                uuid='source',
                workspace_uuid=CTX.workspace_uuid,
                file_name=held,
                status='interrupted',
            )
        )
        assert await preview() == []
        assert await preview() == []
        assert (await service.cleanup_expired_files(CTX))['uploaded_files'] == 0
        assert remaining() == keys
        assert await preview() == [eligible]
        assert await preview() == [eligible]
        assert (await service.cleanup_expired_files(CTX))['uploaded_files'] == 1
        assert remaining() == {held}

        # At the end of a pass the next cleanup must reconsider released holds.
        await db.execute_async(sa.update(File).where(File.uuid == 'source').values(status='completed'))
        for _ in range(2):
            await service.cleanup_expired_files(CTX)
        assert not remaining()
    finally:
        await engine.dispose()
