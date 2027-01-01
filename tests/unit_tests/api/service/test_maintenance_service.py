"""Storage diagnostics and retention against workspace rows and temporary files."""

import datetime
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.platform.message import File
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner import input_spool
from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.maintenance import MaintenanceService
from langbot.pkg.entity.persistence import monitoring
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.bstorage import BinaryStorage
from langbot.pkg.entity.persistence.content import ContentObject
from langbot.pkg.entity.persistence.rag import File as KnowledgeFile
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.persistence.tenant_uow import PersistenceScope
from langbot.pkg.storage.mgr import StorageMgr
from langbot.pkg.storage.providers.localstorage import LocalStorageProvider
from langbot.pkg.storage.providers.s3storage import S3StorageProvider
from langbot.pkg.workspace import WorkspaceService

pytestmark = pytest.mark.asyncio
LOCAL = ExecutionContext('instance', '00000000-0000-0000-0000-00000000000a', 1)
OTHER = ExecutionContext('instance', '00000000-0000-0000-0000-00000000000b', 1)
ROOT = Path('data/storage')


@pytest.fixture
async def service(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'storage': {'cleanup': {}}}),
        logger=logging.getLogger(__name__),
        task_mgr=SimpleNamespace(get_stats=lambda: {'running': 2}),
    )
    engine = create_async_engine('sqlite+aiosqlite://')
    app.persistence_mgr = PersistenceManager(app)
    app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    app.workspace_service = WorkspaceService(app, instance_uuid=LOCAL.instance_uuid)
    app.storage_mgr = StorageMgr(app)
    app.storage_mgr.media_cache = None
    app.storage_mgr.storage_provider = LocalStorageProvider(app)
    models = (
        Workspace,
        WorkspaceExecutionState,
        KnowledgeFile,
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
            await conn.run_sync(Base.metadata.create_all, tables=[model.__table__ for model in models])
            for ctx, source, placement in [(LOCAL, 'local', 'local'), (OTHER, 'cloud_projection', 'cloud')]:
                await conn.execute(
                    sa.insert(Workspace).values(
                        instance_uuid=ctx.instance_uuid,
                        uuid=ctx.workspace_uuid,
                        source=source,
                        name=source,
                        slug=source,
                    )
                )
                await conn.execute(
                    sa.insert(WorkspaceExecutionState).values(
                        instance_uuid=ctx.instance_uuid,
                        workspace_uuid=ctx.workspace_uuid,
                        source=placement,
                    )
                )
        yield MaintenanceService(app)
    finally:
        await engine.dispose()


def object_key(context, name, owner='upload'):
    return StorageMgr.scoped_object_key(context, owner_type=owner, owner='account', key=name)


def upload(name, *, age=60, context=LOCAL, owner='upload'):
    key = object_key(context, name, owner)
    path = ROOT / key
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(b'payload')
    when = time.time() - age * 86400
    os.utime(path, (when, when))
    return key


async def record(service, key, status, context=LOCAL):
    await service.ap.persistence_mgr.execute_async(
        sa.insert(KnowledgeFile).values(
            uuid=key[-32:], workspace_uuid=context.workspace_uuid, file_name=key, status=status
        )
    )


def log(days, suffix=''):
    date = datetime.date.today() - datetime.timedelta(days=days)
    path = Path('data/logs') / f'langbot-{date}.log{suffix}'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'log')
    return path


@pytest.mark.parametrize(
    ('settings', 'days', 'warn'),
    [
        ({}, (7, 3), False),
        ({'uploaded_file_retention_days': 14, 'log_retention_days': 8}, (14, 8), False),
        ({'uploaded_file_retention_days': 'invalid', 'log_retention_days': -1, 'max_files_per_run': 0}, (7, 3), True),
    ],
)
async def test_retention_preview_matches_cleanup_and_keeps_recent_data(service, settings, days, warn, caplog):
    service.ap.instance_config.data['storage']['cleanup'] = settings
    age, history = days
    old = upload('old.txt', age=age + 1)
    recent = upload('new.txt', age=age - 1)
    foreign = upload('other.txt', context=OTHER)
    plugin = upload('plugin.txt', owner='plugin')
    logs = [log(history), log(history, '.wf.1')]
    keep = [log(history - 2), log(history, '.zip')]
    analysis = await service.get_storage_analysis(LOCAL)
    assert analysis['cleanup_policy'] == {'uploaded_file_retention_days': age, 'log_retention_days': history}
    assert any('storage.cleanup.' in r.message for r in caplog.records) is warn
    candidates = analysis['cleanup_candidates']
    (item,) = candidates['uploaded_files']
    assert item['key'] == old and item['size_bytes'] == 7 and 'path' not in item
    assert datetime.datetime.fromisoformat(item['modified_at']).utcoffset() == datetime.timedelta(0)
    assert {item['name'] for item in candidates['log_files']} == {path.name for path in logs}
    assert all(item['size_bytes'] == 3 and 'path' not in item for item in candidates['log_files'])
    assert (ROOT / old).exists() and all(path.exists() for path in logs)
    assert await service.cleanup_expired_files(LOCAL) == {'uploaded_files': 1, 'log_files': 2}
    assert not (ROOT / old).exists() and not any(path.exists() for path in logs)
    assert all(path.exists() for path in keep)
    assert all((ROOT / key).read_bytes() == b'payload' for key in (recent, foreign, plugin))
    assert await service.cleanup_expired_files(LOCAL) == {'uploaded_files': 0, 'log_files': 0}


async def test_cleanup_limit_and_persistent_source_protection(service):
    with pytest.raises(WorkspaceRequiredError):
        await service.cleanup_expired_files(None)
    config = service.ap.instance_config.data['storage']
    config['cleanup']['max_files_per_run'] = 2
    files = {upload(str(i)) for i in range(3)}
    preview = (await service.get_storage_analysis(LOCAL))['cleanup_candidates']['uploaded_files']
    assert len(preview) == 2
    assert (await service.cleanup_expired_files(LOCAL))['uploaded_files'] == 2
    (left,) = files - {item['key'] for item in preview}
    config['use'] = 'persistent'
    assert (await service.get_storage_analysis(LOCAL))['cleanup_candidates']['uploaded_files'] == []
    assert (await service.cleanup_expired_files(LOCAL))['uploaded_files'] == 0
    assert (ROOT / left).read_bytes() == b'payload'


class Bucket:
    """Only substitute boto3 I/O. Keep the provider's pagination and deletion boundary."""

    def __init__(self, keys):
        self.objects = dict.fromkeys(keys, datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=60))

    def get_paginator(self, operation):
        return self

    def paginate(self, *, Bucket, Prefix, StartAfter=''):
        for key, timestamp in self.objects.items():
            if key.startswith(Prefix) and key > StartAfter:
                yield {'Contents': [{'Key': key, 'LastModified': timestamp, 'Size': 7}]}

    def delete_object(self, *, Bucket, Key):
        del self.objects[Key]


async def test_s3_preview_and_cleanup_protect_ongoing_ingestion(service):
    held = [object_key(LOCAL, state, 'upload_document') for state in ('pending', 'processing', 'interrupted')]
    for key, state in zip(held, ('pending', 'processing', 'interrupted'), strict=True):
        await record(service, key, state)
    released = object_key(LOCAL, 'completed', 'upload_document')
    await record(service, released, 'completed')
    image = object_key(LOCAL, 'old.jpg', 'upload_image')
    foreign = object_key(OTHER, 'other.txt')
    invalid = StorageMgr.scoped_prefix(LOCAL, owner_type='upload_document') + 'invalid'
    recent = object_key(LOCAL, 'recent')
    bucket = Bucket([released, image, *held, invalid, foreign])
    bucket.objects[recent] = datetime.datetime.now(datetime.UTC)
    provider = S3StorageProvider(service.ap)
    provider.s3_client, provider.bucket_name = bucket, 'test'
    service.ap.storage_mgr.storage_provider = provider
    preview = (await service.get_storage_analysis(LOCAL))['cleanup_candidates']['uploaded_files']
    assert {item['key'] for item in preview} == {released, image}
    assert (await service.cleanup_expired_files(LOCAL))['uploaded_files'] == 2
    assert set(bucket.objects) == {*held, invalid, recent, foreign}


async def test_cloud_cleanup_is_scoped_but_never_holds_a_session_across_io(service):
    db = service.ap.persistence_mgr
    db.mode = PersistenceMode.CLOUD_RUNTIME
    local = upload('keep')
    old = upload('remove', context=OTHER)
    shared = log(30)

    async def collect(context):
        assert context == OTHER
        assert db.current_scope() == PersistenceScope.workspace(OTHER.workspace_uuid)
        assert db.current_session() is None
        return 3

    service.ap.artifact_service = SimpleNamespace(collect_expired=collect)
    assert await service.cleanup_expired_files(OTHER) == {'uploaded_files': 1, 'log_files': 0, 'artifacts': 3}
    assert db.current_scope() is None
    assert shared.exists() and (ROOT / local).exists() and not (ROOT / old).exists()


async def test_report_totals_runtime_roots_once_and_hides_instance_data_from_other_workspaces(service):
    async def plugin():
        return {'size_bytes': 25, 'directories': [{'key': 'artifacts', 'size_bytes': 25}]}

    async def box(context):
        if context == OTHER:
            raise RuntimeError('offline')
        return {
            'size_bytes': 40,
            'directories': [{'key': 'workspace', 'size_bytes': 40}, {'key': 'mcp', 'kind': 'detail', 'size_bytes': 30}],
            'active_sessions': 1,
            'managed_processes': 2,
            'workspace_usage': {'durable': {'sessions': 1}},
        }

    app = service.ap
    app.plugin_connector = SimpleNamespace(handler=SimpleNamespace(get_storage_analysis=plugin))
    app.box_service = SimpleNamespace(get_storage_analysis=box)
    app.skill_repository = SimpleNamespace(storage_root=lambda ctx: Path('skills') / ctx.workspace_uuid)
    skills = app.skill_repository.storage_root(LOCAL)
    skills.mkdir(parents=True)
    (skills / 'entry').write_bytes(b'12')
    Path('data/langbot.db').write_bytes(b'abc')
    log(10)
    upload('local')
    upload('foreign', context=OTHER)
    report = await service.get_storage_analysis(LOCAL)
    assert datetime.datetime.fromisoformat(report['generated_at']).tzinfo is not None
    assert report['tasks'] == {'running': 2}
    assert report['database']['type'] == 'sqlite'
    assert {s['key']: (s['size_bytes'], s['file_count']) for s in report['sections']} == {
        'database': (3, 1),
        'storage': (14, 2),
        'logs': (3, 1),
        'skills': (2, 1),
        'vector_store': (0, 0),
        'temp': (0, 0),
    }
    assert report['total_size_bytes'] == 22 + 25 + 40
    processes = {p['key']: p for p in report['processes']}
    assert processes['langbot']['size_bytes'] == 22
    assert processes['plugin_runtime']['directories'][0]['key'] == 'artifacts'
    assert processes['box_runtime']['directories'][1]['key'] == 'mcp'
    assert processes['box_runtime']['managed_processes'] == 2
    assert processes['box_runtime']['workspace_usage'] == {'durable': {'sessions': 1}}
    report = await service.get_storage_analysis(OTHER)
    assert report['total_size_bytes'] == 7
    assert report['tasks'] == {} and report['cleanup_candidates']['log_files'] == []
    assert {s['key'] for s in report['sections']} == {'storage', 'skills'}
    assert {p['key']: p['status'] for p in report['processes']} == {
        'langbot': 'available',
        'plugin_runtime': 'not_applicable',
        'box_runtime': 'unavailable',
    }


async def test_external_database_has_no_local_path_and_each_directory_is_scanned_once(service, monkeypatch):
    service.ap.instance_config.data['database'] = {'use': 'postgresql'}
    nested = Path('data/temp/nested')
    nested.mkdir(parents=True)
    (nested / 'file').write_bytes(b'abc')
    outside = Path('outside')
    outside.write_bytes(b'x' * 4096)
    link = nested / 'link'
    try:
        link.symlink_to(outside.resolve())
    except OSError:
        pytest.skip('This host does not permit creating symbolic links')
    scan = os.scandir
    visited = []

    def count(path='.'):
        if not isinstance(path, int):
            visited.append(Path(path).resolve())
        return scan(path)

    monkeypatch.setattr(os, 'scandir', count)
    report = await service.get_storage_analysis(LOCAL)
    assert report['database']['type'] == 'postgresql'
    sections = {item['key']: item for item in report['sections']}
    assert sections['database']['path'] == '' and not sections['database']['exists']
    assert not sections['logs']['exists']
    assert sections['temp']['file_count'] == 2
    assert report['total_size_bytes'] == 3 + link.lstat().st_size
    assert all(visited.count(p.resolve()) == 1 for p in (nested, nested.parent))


async def test_overlarge_limit_still_caps_the_s3_preview(service):
    service.ap.instance_config.data['storage']['cleanup']['max_files_per_run'] = 999999
    provider = S3StorageProvider(service.ap)
    provider.s3_client = Bucket(object_key(LOCAL, str(i)) for i in range(10001))
    provider.bucket_name = 'test'
    service.ap.storage_mgr.storage_provider = provider
    preview = (await service.get_storage_analysis(LOCAL))['cleanup_candidates']['uploaded_files']
    assert len(preview) == 10000


async def test_monitoring_and_binary_stats_respect_workspace_and_query_budget(service):
    engine = service.ap.persistence_mgr.get_db_engine()
    async with engine.begin() as conn:
        for i, ctx in enumerate([LOCAL, OTHER, OTHER]):
            await conn.execute(
                sa.insert(monitoring.MonitoringMessage).values(
                    id=str(i),
                    workspace_uuid=ctx.workspace_uuid,
                    timestamp=datetime.datetime(2026, 1, 1),
                    bot_id='bot',
                    bot_name='Bot',
                    pipeline_id='pipeline',
                    pipeline_name='Pipeline',
                    message_content='hello',
                    session_id='same-session',
                    status='success',
                    level='info',
                )
            )
        for ctx, value in ((LOCAL, b'aaa'), (OTHER, b'bbbbb')):
            await conn.execute(
                sa.insert(BinaryStorage).values(
                    workspace_uuid=ctx.workspace_uuid,
                    unique_key=ctx.workspace_uuid,
                    key='same',
                    owner_type='plugin',
                    owner='same',
                    value=value,
                )
            )

    # Bound the round trips for placement, all monitoring categories, binary bytes and file resources.
    statements = 0

    @sa.event.listens_for(engine.sync_engine, 'before_cursor_execute')
    def count(*args):
        nonlocal statements
        statements += 1

    report = await service.get_storage_analysis(LOCAL)
    assert statements <= 4
    expected = dict.fromkeys(
        ('messages', 'llm_calls', 'tool_calls', 'embedding_calls', 'errors', 'sessions', 'feedback'), 0
    )
    assert report['database']['monitoring_counts'] == {**expected, 'messages': 1}
    assert report['database']['binary_storage'] == {'count': 1, 'size_bytes': 3}
    other = (await service.get_storage_analysis(OTHER))['database']
    assert other['monitoring_counts'] == {**expected, 'messages': 2}
    assert other['binary_storage'] == {'count': 1, 'size_bytes': 5}

    # Simulate a database without blob-length support. Counting records must still work.
    async with engine.connect() as conn:
        await conn.run_sync(lambda c: c.connection.create_function('length', 1, None))
    degraded = await service.get_storage_analysis(LOCAL)
    assert degraded['database']['binary_storage'] == {'count': 1, 'size_bytes': None}


async def test_file_resources_separate_holds_objects_and_process_reservations(service):
    workspace = LOCAL.workspace_uuid
    private = 'private-value'
    engine = service.ap.persistence_mgr.get_db_engine()
    async with engine.begin() as conn:
        for ref, scope, size, kind in [
            ('input', workspace, 23, 'artifact'),
            ('image', workspace, 7, 'public_media'),
            ('checkpoint', workspace, 13, 'workspace_checkpoint'),
            ('other', OTHER.workspace_uuid, 999, 'artifact'),
        ]:
            await conn.execute(
                sa.insert(ContentObject).values(
                    workspace_uuid=scope,
                    ref=ref,
                    size=size,
                    owner_type=kind,
                    owner=private,
                    public_media=kind == 'public_media',
                    key=private,
                    digest=private,
                    backend='database',
                )
            )
        await conn.execute(
            sa.insert(Artifact).values(
                workspace_uuid=workspace,
                id=private,
                owner_type='account',
                owner_id=private,
                name=private,
                mime_type='text/plain',
                size=23,
                digest=private,
                content_ref='input',
            )
        )
        for holder in ('principal', 'run_input', 'knowledge_file', 'read_lease'):
            await conn.execute(
                sa.insert(ArtifactReference).values(
                    workspace_uuid=workspace,
                    artifact_id=private,
                    holder_type=holder,
                    holder_id=private,
                    expires_at=datetime.datetime(2020, 1, 1) if holder == 'read_lease' else None,
                )
            )
    spool = input_spool.RunSpool()
    before = input_spool.resource_stats(include_instance=True)
    try:
        await spool.acquire(File(base64='aG9sZA=='), None, limit=4)
        local = Path('input.txt')
        local.write_bytes(b'x' * 23)
        await spool.acquire(File(path=str(local)), None, limit=None)
        stats = (await service.get_storage_analysis(LOCAL))['file_resources']
        assert stats['inputs']['max_instance_memory_bytes'] > 0
        assert stats['limits']['max_run_output_files'] > 0
        assert stats['inputs']['memory_reserved_bytes'] == before['memory_reserved_bytes'] + 4
        assert stats['inputs']['spool_reserved_bytes'] == before['spool_reserved_bytes'] + 23
        assert stats['artifacts'] == {'no_expiry': {'count': 1, 'size_bytes': 23}}
        assert stats['content_objects'] == {
            'artifact': {'count': 1, 'size_bytes': 23},
            'public_media': {'count': 1, 'size_bytes': 7},
            'workspace_checkpoint': {'count': 1, 'size_bytes': 13},
        }
        assert stats['references'] == {
            role: {'count': 1} for role in ('principal', 'run_input', 'business', 'expired_lease')
        }
        assert private not in str(stats)
        other = (await service.get_storage_analysis(OTHER))['file_resources']
        assert other['content_objects'] == {'artifact': {'count': 1, 'size_bytes': 999}}
        assert other['references'] == other['artifacts'] == {}
        assert 'spool_reserved_bytes' not in other['inputs']
        assert 'memory_reserved_bytes' not in other['inputs']
    finally:
        spool.close()
    assert input_spool.resource_stats(include_instance=True) == before
