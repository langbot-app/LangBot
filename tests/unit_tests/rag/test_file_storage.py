"""File admission, ingestion and cleanup through the real task manager and scoped storage."""

import asyncio
from dataclasses import replace
import io
import logging
import random
from types import SimpleNamespace
import zipfile

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.core.taskmgr import AsyncTaskManager, TaskCapacityError
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.rag.knowledge.kbmgr import RuntimeKnowledgeBase
from langbot.pkg.storage.mgr import StorageMgr
from langbot.pkg.storage.providers import localstorage
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from tests.utils.knowledge_service import CONTEXT, ENGINE

pytestmark = pytest.mark.asyncio


class Engine:
    """Observe the bytes and identity delivered to the plugin, including partially accepted archives."""

    def __init__(self, root):
        self.root = root
        self.documents = {}
        self.deleted = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.outcome = 'completed'

    async def require_workspace_context(self, context):
        assert context == CONTEXT
        return context

    async def call_rag_ingest(self, plugin, request):
        assert plugin == ENGINE and request['knowledge_base_id'] == 'library'
        file = request['file_object']
        name = file['storage_path']
        body = (self.root / name).read_bytes()
        assert file['metadata']['file_size'] == len(body)
        self.documents[name] = body
        self.started.set()
        await self.release.wait()
        if self.outcome == 'offline':
            raise TimeoutError('engine unavailable')
        return {'document_id': ' engine-id ', 'status': self.outcome, 'error_message': 'parser rejected'}

    async def call_rag_delete_document(self, plugin, document_id, kb_id):
        self.deleted.append((plugin, document_id, kb_id))
        if self.outcome == 'offline':
            raise TimeoutError('engine unavailable')
        return True

    def retained(self):
        return {p.relative_to(self.root).as_posix() for p in self.root.rglob('*') if p.is_file()}


@pytest.fixture
async def kb(tmp_path, monkeypatch):
    async def binding(workspace_uuid, *, expected_generation):
        assert workspace_uuid == CONTEXT.workspace_uuid and expected_generation == CONTEXT.placement_generation
        return CONTEXT

    root = tmp_path / 'uploads'
    monkeypatch.setattr(localstorage, 'LOCAL_STORAGE_PATH', str(root))
    app = SimpleNamespace(
        logger=logging.getLogger(__name__),
        event_loop=asyncio.get_running_loop(),
        workspace_service=SimpleNamespace(get_execution_binding=binding),
        instance_config=SimpleNamespace(data={}),
        plugin_connector=Engine(root),
    )
    app.task_mgr = AsyncTaskManager(app)
    app.storage_mgr = StorageMgr(app)
    app.storage_mgr.storage_provider = localstorage.LocalStorageProvider(app)
    db = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "library.db"}')
    app.persistence_mgr = PersistenceManager(app)
    app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: db)
    library = KnowledgeBase(uuid='library', workspace_uuid=CONTEXT.workspace_uuid, knowledge_engine_plugin_id=ENGINE)
    try:
        async with db.begin() as conn:
            for model in (KnowledgeBase, File):
                await conn.run_sync(model.__table__.create)
        await app.persistence_mgr.execute_async(
            sa.insert(KnowledgeBase).values(
                uuid=library.uuid, workspace_uuid=CONTEXT.workspace_uuid, knowledge_engine_plugin_id=ENGINE
            )
        )
        yield RuntimeKnowledgeBase(app, library, CONTEXT)
    finally:
        app.plugin_connector.release.set()
        await app.task_mgr.wait_all()
        await db.dispose()


async def upload(kb, body, name='input.zip'):
    return await kb.ap.storage_mgr.save_scoped(
        CONTEXT, owner_type='upload_document', owner='editor', key=name, value=body
    )


async def files(kb):
    async with kb.ap.persistence_mgr.get_db_engine().connect() as conn:
        return (await conn.execute(sa.select(File))).all()


def archive(entries, compressed=False):
    buffer = io.BytesIO()
    with zipfile.ZipFile(
        buffer,
        'w',
        compression=zipfile.ZIP_DEFLATED if compressed else zipfile.ZIP_STORED,
        compresslevel=1 if compressed else None,
    ) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
        zf.mkdir('emptydir')
    return buffer.getvalue()


@pytest.mark.parametrize('outcome', ['completed', 'failed', 'offline'])
async def test_tracking_and_recovery_follow_the_confirmed_engine_outcome(kb, outcome):
    plugin = kb.ap.plugin_connector
    plugin.outcome = outcome
    plugin.release.clear()
    manager = kb.ap.task_mgr
    key = await upload(kb, b'guide', 'guide.pdf')
    task_id = await kb.store_file(CONTEXT, key)
    task = manager.get_task_by_id(
        task_id, workspace_uuid=CONTEXT.workspace_uuid, placement_generation=CONTEXT.placement_generation
    )
    assert task is not None and task.kind == 'knowledge-operation' and task.task_type == 'user'
    assert key in task.label and key in task.name
    await asyncio.wait_for(plugin.started.wait(), 5)
    (pending,) = await files(kb)
    assert pending.status == 'processing' and pending.file_name == key
    assert task.to_public_dict()['status'] == 'running'
    assert plugin.documents == {key: b'guide'} and plugin.retained() == {key}

    plugin.release.set()
    await manager.wait_all()
    (stored,) = await files(kb)
    assert stored.uuid == pending.uuid and stored.kb_id == kb.get_uuid()
    if outcome == 'offline':
        assert isinstance(task.assume_exception(), TimeoutError)
        assert stored.status == 'interrupted' and stored.engine_document_id is None
        assert plugin.retained() == {key}
        return
    assert stored.status == outcome and stored.engine_document_id == ' engine-id '
    assert not plugin.retained()
    if outcome == 'failed':
        assert str(task.assume_exception()) == 'parser rejected'
    else:
        assert task.to_public_dict()['status'] == 'succeeded'

    plugin.outcome = 'offline'
    with pytest.raises(RuntimeError, match='did not confirm'):
        await kb.delete_file(CONTEXT, stored.uuid)
    assert await files(kb) == [stored]
    plugin.outcome = 'completed'
    await kb.delete_file(CONTEXT, stored.uuid)
    assert plugin.deleted == [(ENGINE, ' engine-id ', kb.get_uuid())] * 2
    assert not await files(kb)


async def test_cloud_worker_opens_a_fresh_workspace_transaction_before_reading(kb):
    app = kb.ap
    db = app.persistence_mgr
    db.mode = PersistenceMode.CLOUD_RUNTIME
    parent = asyncio.current_task()
    worker_reads = []

    async def binding(workspace_uuid, *, expected_generation):
        if asyncio.current_task() is not parent and not worker_reads:
            result = await db.execute_async(
                sa.select(KnowledgeBase.uuid).where(KnowledgeBase.workspace_uuid == workspace_uuid)
            )
            worker_reads.append(result.scalar_one())
        return CONTEXT

    app.workspace_service.get_execution_binding = binding
    async with db.tenant_uow(CONTEXT.workspace_uuid):
        key = await upload(kb, b'PDF', 'doc.pdf')
        task_id = await kb.store_file(CONTEXT, key)
        assert not app.plugin_connector.documents
    await app.task_mgr.get_task_by_id(task_id).task
    assert worker_reads == [kb.get_uuid()]
    assert (await files(kb))[0].status == 'completed'


async def test_only_existing_uploads_in_the_current_workspace_and_generation_can_be_admitted(kb):
    other = replace(CONTEXT, workspace_uuid='00000000-0000-0000-0000-00000000000b')
    stale = replace(CONTEXT, placement_generation=1)

    def key(scope, kind='upload_document'):
        return StorageMgr.scoped_object_key(scope, owner_type=kind, owner='editor', key='doc.pdf')

    invalid = [key(other), key(stale), key(CONTEXT, 'plugin_config'), 'raw.pdf']
    for name in invalid:
        await kb.ap.storage_mgr.storage_provider.save(name, b'data')
    for name in [*invalid, key(CONTEXT)]:
        with pytest.raises(WorkspaceNotFoundError, match='Upload not found'):
            await kb.store_file(CONTEXT, name)
    assert kb.ap.plugin_connector.retained() == set(invalid)
    assert not await files(kb) and not kb.ap.task_mgr.get_all_tasks()


async def accepted(kb, data, expected):
    plugin = kb.ap.plugin_connector
    key = await upload(kb, data)
    first = await kb.store_file(CONTEXT, key)
    tasks = kb.ap.task_mgr.get_all_tasks()
    assert len(tasks) == len(expected) and tasks[0].id == first
    await asyncio.gather(*(task.task for task in tasks))
    rows = await files(kb)
    assert len(rows) == len(expected)
    assert all(
        row.status == 'completed' and row.workspace_uuid == CONTEXT.workspace_uuid and row.kb_id == kb.get_uuid()
        for row in rows
    )
    assert set(plugin.documents) == {row.file_name for row in rows}
    for row in rows:
        StorageMgr.require_scoped_object_key(
            CONTEXT,
            row.file_name,
            expected_owner_type='upload_document',
            expected_owner=f'knowledge-base:{kb.get_uuid()}',
        )
    actual = [(row.extension, plugin.documents[row.file_name]) for row in rows]
    # Compare every byte but keep multi-megabyte documents out of pytest diffs and JUnit.
    if sorted(actual) != sorted(expected):

        def describe(members):
            import hashlib

            return sorted((suffix, len(body), hashlib.sha256(body).hexdigest()[:12]) for suffix, body in members)

        pytest.fail(
            f'Ingested bytes differ (extension, size, SHA-256 prefix). '
            f'Expected {describe(expected)}, received {describe(actual)}'
        )
    assert not plugin.retained()


async def test_supported_members_keep_their_bytes_when_a_sibling_is_corrupt(kb):
    payload = b'\xff\xfe\x00\x80\r\n'
    data = archive(
        {
            'bad.txt': b'bad checksum',
            'subdir/aa.MD': payload,
            'nested\\empty.TXT': b'',
            'nested\\.hidden\\ignored.md': b'hidden',
            '__MACOSX/note.txt': b'metadata',
            'image.png': b'image',
            'page.html': b'page',
            'doc.pdf': b'PDF',
        }
    )
    data = data.replace(b'aa.MD', 'é.MD'.encode()).replace(b'bad checksum', b'CRC mismatch')
    await accepted(kb, data, [('md', payload), ('txt', b''), ('html', b'page'), ('pdf', b'PDF')])


async def rejected(kb, data, message, exception=ValueError):
    key = await upload(kb, data)
    with pytest.raises(exception, match=message):
        await kb.store_file(CONTEXT, key)
    assert not kb.ap.plugin_connector.retained()
    assert not await files(kb) and not kb.ap.task_mgr.get_all_tasks()


@pytest.mark.parametrize(
    ('data', 'exception', 'message'),
    [
        (b'', zipfile.BadZipFile, 'File is not a zip file'),
        (archive({'note.txt': b'x'})[:-22], zipfile.BadZipFile, 'File is not a zip file'),
        (archive({}), ValueError, 'No supported files found'),
        (archive({'x.txt': b'x'}).replace(b'x.txt', b'\xff.txt'), UnicodeDecodeError, 'utf-8'),
        (archive({'image.png': b'image'}), ValueError, 'No supported files found'),
        (archive({f'doc-{i}.txt': b'text' for i in range(9)}), ValueError, 'too many supported documents'),
        (archive({'doc.txt': b'A' * 1024**2}, True), ValueError, 'compression-ratio limit'),
    ],
    ids=['empty', 'truncated', 'no-entries', 'invalid-utf8', 'unsupported', 'document-count', 'ratio'],
)
async def test_invalid_archives_publish_nothing(kb, data, exception, message):
    await rejected(kb, data, message, exception)


@pytest.mark.parametrize('extra', [False, True])
async def test_entry_budget_also_counts_unsupported_entries_and_directories(kb, extra):
    data = archive({'note.txt': b'hello', **{f'{i}.png': b'' for i in range(1022 + extra)}})
    if extra:
        await rejected(kb, data, 'too many entries')
    else:
        await accepted(kb, data, [('txt', b'hello')])


@pytest.mark.parametrize('extra', [False, True])
async def test_archive_read_limit_is_inclusive_and_does_not_consume_unread_uploads(kb, extra):
    data = archive({'note.txt': b'payload'})
    key = await upload(kb, data)
    limit = len(data) - extra
    kb.ap.instance_config.data['storage'] = {'max_object_read_bytes': limit}
    if extra:
        with pytest.raises(ValueError, match=f'exceeds the {limit}-byte read limit'):
            await kb.store_file(CONTEXT, key)
        assert kb.ap.plugin_connector.retained() == {key}
        assert not await files(kb) and not kb.ap.task_mgr.get_all_tasks()
    else:
        await kb.store_file(CONTEXT, key)
        await kb.ap.task_mgr.wait_all()
        assert list(kb.ap.plugin_connector.documents.values()) == [b'payload']
        assert not kb.ap.plugin_connector.retained()


LIMIT = 10 * 1024**2


@pytest.mark.parametrize(
    ('sizes', 'error'),
    [
        ([LIMIT] * 4 + [0] * 4, None),
        ([1, LIMIT + 1], 'ZIP document exceeds the file size limit: doc-1.txt'),
        ([LIMIT] * 4 + [1], 'ZIP documents exceed the uncompressed size limit'),
    ],
    ids=['inclusive', 'member-one-byte-over', 'total-one-byte-over'],
)
async def test_document_limits_apply_to_the_whole_archive_before_publishing(kb, sizes, error):
    # Keep the ratio below the compression limit even for large members.
    padding = random.Random(0).randbytes(2048) + bytes(65536)
    entries = {}
    for i, size in enumerate(sizes):
        block = bytes([i]) + padding
        entries[f'doc-{i}.txt'] = (block * (size // len(block) + 1))[:size]
    data = archive(entries, compressed=True)
    if error:
        await rejected(kb, data, error)
    else:
        await accepted(kb, data, [('txt', body) for body in entries.values()])


@pytest.mark.parametrize('capacity', [False, True], ids=['continue', 'queue-full'])
async def test_mid_import_rejection_preserves_only_accepted_documents(kb, capacity):
    app = kb.ap
    plugin = app.plugin_connector
    plugin.release.clear()
    data = archive({'first.md': b'first', 'rejected.pdf': b'rejected', 'last.txt': b'last'})
    key = await upload(kb, data)
    if capacity:
        app.instance_config.data['system'] = {'task_retention': {'max_active_user_tasks_per_workspace': 1}}
        with pytest.raises(TaskCapacityError):
            await kb.store_file(CONTEXT, key)
        expected = {'md': b'first'}
    else:
        create = app.task_mgr.create_user_task

        def admit(coro, *, name, **kwargs):
            if name.endswith('.pdf'):
                raise RuntimeError('task rejected')
            return create(coro, name=name, **kwargs)

        app.task_mgr.create_user_task = admit
        await kb.store_file(CONTEXT, key)
        expected = {'md': b'first', 'txt': b'last'}

    rows = await files(kb)
    assert sorted(row.extension for row in rows) == sorted(expected)
    assert plugin.retained() == {row.file_name for row in rows}
    plugin.release.set()
    await app.task_mgr.wait_all()
    assert plugin.documents == {row.file_name: expected[row.extension] for row in rows}
    assert not plugin.retained()
