"""Tenant-aware behavioral tests for RAGRuntimeService backed by real SQLite and StorageMgr."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import pytest_asyncio
import sqlalchemy
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.rag.service.runtime import RAGRuntimeService
from langbot.pkg.storage import provider as storage_provider
from langbot.pkg.storage.mgr import StorageMgr
from langbot.pkg.workspace.errors import WorkspaceNotFoundError

WORKSPACE_A = '00000000-0000-0000-0000-00000000000a'
WORKSPACE_B = '00000000-0000-0000-0000-00000000000b'

CONTEXT_A = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid=WORKSPACE_A,
    placement_generation=4,
)
CONTEXT_B = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid=WORKSPACE_B,
    placement_generation=2,
)


class _SilentLogger:
    def debug(self, *_args, **_kwargs) -> None:
        pass

    def info(self, *_args, **_kwargs) -> None:
        pass

    def warning(self, *_args, **_kwargs) -> None:
        pass

    def error(self, *_args, **_kwargs) -> None:
        pass


class _StaticWorkspaceService:
    def __init__(self, bindings: dict[str, tuple[str, int]]) -> None:
        self._bindings = bindings

    async def get_execution_binding(self, workspace_uuid: str, expected_generation: int | None = None):
        if workspace_uuid not in self._bindings:
            raise WorkspaceNotFoundError('Workspace not found')
        instance_uuid, generation = self._bindings[workspace_uuid]
        if expected_generation is not None and expected_generation != generation:
            raise WorkspaceNotFoundError('Generation mismatch')
        return SimpleNamespace(
            instance_uuid=instance_uuid,
            workspace_uuid=workspace_uuid,
            placement_generation=generation,
        )


class _MemoryStorageProvider(storage_provider.StorageProvider):
    def __init__(self, ap) -> None:
        super().__init__(ap)
        self.objects: dict[str, bytes] = {}

    async def save(self, key: str, value: bytes) -> None:
        self.objects[key] = value

    async def load(self, key: str) -> bytes:
        return self.objects.get(key, b'')

    async def load_bounded(self, key: str, *, max_bytes: int) -> bytes:
        data = self.objects.get(key, b'')
        if len(data) > max_bytes:
            raise ValueError('Object exceeds max_bytes')
        return data

    async def exists(self, key: str) -> bool:
        return key in self.objects

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)

    async def delete_dir_recursive(self, prefix: str) -> None:
        for key in [k for k in self.objects if k.startswith(prefix)]:
            self.objects.pop(key, None)

    async def size(self, key: str) -> int:
        return len(self.objects.get(key, b''))


class _InMemoryVectorDB:
    def __init__(self) -> None:
        self.records: dict[str, list[dict]] = {}
        self.last_search_args: dict | None = None
        self.last_delete_args: dict | None = None
        self.last_list_args: dict | None = None

    async def upsert(
        self,
        *,
        execution_context: ExecutionContext,
        knowledge_base_uuid: str,
        vectors: list[list[float]],
        ids: list[str],
        metadata: list[dict] | None = None,
        documents: list[str] | None = None,
    ) -> None:
        bucket = self.records.setdefault(knowledge_base_uuid, [])
        metas = metadata if metadata is not None else [{} for _ in ids]
        docs = documents if documents is not None else ['' for _ in ids]
        for idx, rec_id in enumerate(ids):
            bucket[:] = [item for item in bucket if item['id'] != rec_id]
            bucket.append(
                {
                    'id': rec_id,
                    'workspace_uuid': execution_context.workspace_uuid,
                    'vector': vectors[idx],
                    'metadata': metas[idx],
                    'document': docs[idx],
                }
            )

    async def search(
        self,
        *,
        execution_context: ExecutionContext,
        knowledge_base_uuid: str,
        query_vector: list[float],
        limit: int,
        filter: dict | None = None,
        search_type: str = 'vector',
        query_text: str = '',
        vector_weight: float | None = None,
    ) -> list[dict]:
        self.last_search_args = {
            'execution_context': execution_context,
            'knowledge_base_uuid': knowledge_base_uuid,
            'query_vector': query_vector,
            'limit': limit,
            'filter': filter,
            'search_type': search_type,
            'query_text': query_text,
            'vector_weight': vector_weight,
        }
        items = list(self.records.get(knowledge_base_uuid, []))
        if filter:
            items = [item for item in items if all(item['metadata'].get(k) == v for k, v in filter.items())]
        return items[:limit]

    async def delete_by_file_id(
        self,
        *,
        execution_context: ExecutionContext,
        knowledge_base_uuid: str,
        file_ids: list[str],
    ) -> None:
        self.last_delete_args = {
            'kind': 'file_ids',
            'execution_context': execution_context,
            'knowledge_base_uuid': knowledge_base_uuid,
            'file_ids': list(file_ids),
        }
        bucket = self.records.get(knowledge_base_uuid, [])
        bucket[:] = [item for item in bucket if item['metadata'].get('file_id') not in set(file_ids)]

    async def delete_by_filter(
        self,
        *,
        execution_context: ExecutionContext,
        knowledge_base_uuid: str,
        filter: dict,
    ) -> int:
        self.last_delete_args = {
            'kind': 'filter',
            'execution_context': execution_context,
            'knowledge_base_uuid': knowledge_base_uuid,
            'filter': dict(filter),
        }
        bucket = self.records.get(knowledge_base_uuid, [])
        kept = [item for item in bucket if not all(item['metadata'].get(k) == v for k, v in filter.items())]
        removed = len(bucket) - len(kept)
        bucket[:] = kept
        return removed

    async def list_by_filter(
        self,
        *,
        execution_context: ExecutionContext,
        knowledge_base_uuid: str,
        filter: dict | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict], int]:
        self.last_list_args = {
            'execution_context': execution_context,
            'knowledge_base_uuid': knowledge_base_uuid,
            'filter': filter,
            'limit': limit,
            'offset': offset,
        }
        items = list(self.records.get(knowledge_base_uuid, []))
        if filter:
            items = [item for item in items if all(item['metadata'].get(k) == v for k, v in filter.items())]
        return items[offset : offset + limit], len(items)


class _FakeArtifactService:
    def __init__(self, payloads: dict[str, bytes], on_read=None) -> None:
        self.payloads = payloads
        self.on_read = on_read
        self.calls: list[dict] = []

    async def read_business(
        self,
        execution_context: ExecutionContext,
        artifact_id: str,
        *,
        holder_type: str,
        holder_id: str,
        max_bytes: int,
    ) -> dict[str, bytes]:
        self.calls.append(
            {
                'workspace_uuid': execution_context.workspace_uuid,
                'artifact_id': artifact_id,
                'holder_type': holder_type,
                'holder_id': holder_id,
                'max_bytes': max_bytes,
            }
        )
        if self.on_read is not None:
            await self.on_read()
        return {'content': self.payloads[artifact_id]}


@pytest_asyncio.fixture
async def rag_env(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "rag_runtime.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    doc_key_a = StorageMgr.scoped_object_key(
        CONTEXT_A,
        owner_type='upload_document',
        owner='file-a',
        key='doc.pdf',
    )
    missing_key_a = StorageMgr.scoped_object_key(
        CONTEXT_A,
        owner_type='upload_document',
        owner='file-missing',
        key='missing.pdf',
    )
    doc_key_b = StorageMgr.scoped_object_key(
        CONTEXT_B,
        owner_type='upload_document',
        owner='file-b',
        key='secret.pdf',
    )

    async with engine.begin() as conn:
        await conn.execute(
            sqlalchemy.insert(Workspace),
            [
                {
                    'uuid': WORKSPACE_A,
                    'instance_uuid': 'instance-a',
                    'name': 'Workspace A',
                    'slug': 'ws-a',
                    'source': 'cloud_projection',
                },
                {
                    'uuid': WORKSPACE_B,
                    'instance_uuid': 'instance-a',
                    'name': 'Workspace B',
                    'slug': 'ws-b',
                    'source': 'cloud_projection',
                },
            ],
        )
        await conn.execute(
            sqlalchemy.insert(KnowledgeBase),
            [
                {
                    'uuid': 'kb-a',
                    'workspace_uuid': WORKSPACE_A,
                    'name': 'KB A',
                    'description': '',
                    'collection_id': 'col-a',
                    'retrieval_mode': 'legacy',
                    'deleting': False,
                    'knowledge_engine_plugin_id': 'acme/engine-a',
                },
                {
                    'uuid': 'kb-deleting',
                    'workspace_uuid': WORKSPACE_A,
                    'name': 'Deleting KB',
                    'description': '',
                    'collection_id': 'col-deleting',
                    'retrieval_mode': 'legacy',
                    'deleting': True,
                    'knowledge_engine_plugin_id': 'acme/engine-a',
                },
                {
                    'uuid': 'kb-fulltext',
                    'workspace_uuid': WORKSPACE_A,
                    'name': 'Fulltext KB',
                    'description': '',
                    'collection_id': 'col-fulltext',
                    'retrieval_mode': 'full_text',
                    'deleting': False,
                    'knowledge_engine_plugin_id': 'acme/engine-a',
                },
                {
                    'uuid': 'kb-b',
                    'workspace_uuid': WORKSPACE_B,
                    'name': 'KB B',
                    'description': '',
                    'collection_id': 'col-b',
                    'retrieval_mode': 'legacy',
                    'deleting': False,
                    'knowledge_engine_plugin_id': 'acme/engine-b',
                },
            ],
        )
        await conn.execute(
            sqlalchemy.insert(File),
            [
                {
                    'uuid': 'file-a',
                    'workspace_uuid': WORKSPACE_A,
                    'kb_id': 'kb-a',
                    'file_name': doc_key_a,
                    'extension': '.pdf',
                    'status': 'completed',
                    'artifact_id': None,
                },
                {
                    'uuid': 'file-missing',
                    'workspace_uuid': WORKSPACE_A,
                    'kb_id': 'kb-a',
                    'file_name': missing_key_a,
                    'extension': '.pdf',
                    'status': 'completed',
                    'artifact_id': None,
                },
                {
                    'uuid': 'file-art-a',
                    'workspace_uuid': WORKSPACE_A,
                    'kb_id': 'kb-a',
                    'file_name': 'artifact-backed.pdf',
                    'extension': '.pdf',
                    'status': 'completed',
                    'artifact_id': 'art-a',
                },
                {
                    'uuid': 'file-b',
                    'workspace_uuid': WORKSPACE_B,
                    'kb_id': 'kb-b',
                    'file_name': doc_key_b,
                    'extension': '.pdf',
                    'status': 'completed',
                    'artifact_id': 'art-b',
                },
            ],
        )

    ap = SimpleNamespace(
        logger=_SilentLogger(),
        instance_config=SimpleNamespace(data={'storage': {'use': 'local'}}),
        workspace_service=_StaticWorkspaceService(
            {
                WORKSPACE_A: ('instance-a', 4),
                WORKSPACE_B: ('instance-a', 2),
            }
        ),
        vector_db_mgr=_InMemoryVectorDB(),
        artifact_service=_FakeArtifactService({'art-a': b'artifact-bytes-a', 'art-b': b'artifact-bytes-b'}),
    )
    persistence_mgr = PersistenceManager(ap)
    persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    ap.persistence_mgr = persistence_mgr

    storage_mgr = StorageMgr(ap)
    memory_provider = _MemoryStorageProvider(ap)
    await memory_provider.save(doc_key_a, b'content-a')
    await memory_provider.save(doc_key_b, b'content-b')
    storage_mgr.storage_provider = memory_provider
    ap.storage_mgr = storage_mgr

    service = RAGRuntimeService(ap)
    try:
        yield SimpleNamespace(
            ap=ap,
            service=service,
            engine=engine,
            doc_key_a=doc_key_a,
            missing_key_a=missing_key_a,
            doc_key_b=doc_key_b,
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_execution_context_validation_fails_closed(rag_env):
    service = rag_env.service

    with pytest.raises(WorkspaceRequiredError, match='ExecutionContext is required'):
        await service.vector_search(None, 'kb-a', [0.1], 3)  # type: ignore[arg-type]

    for bad_ctx in (
        ExecutionContext(instance_uuid=' ', workspace_uuid=WORKSPACE_A, placement_generation=4),
        ExecutionContext(instance_uuid='instance-a', workspace_uuid='', placement_generation=4),
        ExecutionContext(instance_uuid='instance-a', workspace_uuid=WORKSPACE_A, placement_generation=0),
        ExecutionContext(instance_uuid='other-instance', workspace_uuid=WORKSPACE_A, placement_generation=4),
    ):
        with pytest.raises(WorkspaceRequiredError):
            await service.vector_search(bad_ctx, 'kb-a', [0.1], 3)

    rag_env.ap.workspace_service = None
    with pytest.raises(WorkspaceRequiredError, match='unavailable'):
        await service.vector_search(CONTEXT_A, 'kb-a', [0.1], 3)


@pytest.mark.asyncio
async def test_kb_resolution_enforces_workspace_isolation_and_deleting_write_fence(rag_env):
    service = rag_env.service
    vdb = rag_env.ap.vector_db_mgr

    # Resolve owning workspace KB by logical collection_id and store vectors.
    await service.vector_upsert(
        CONTEXT_A,
        'col-a',
        [[0.1, 0.2]],
        ['chunk-a'],
        metadata=[{'file_id': 'file-a'}],
        documents=['hello'],
    )
    assert len(vdb.records['kb-a']) == 1

    # Workspace A cannot access Workspace B's KB by uuid or collection_id.
    for target in ('kb-b', 'col-b', '', 'nonexistent'):
        with pytest.raises(WorkspaceNotFoundError):
            await service.vector_search(CONTEXT_A, target, [0.1, 0.2], 5)
        with pytest.raises(WorkspaceNotFoundError):
            await service.vector_upsert(CONTEXT_A, target, [[0.1, 0.2]], ['x'])
        with pytest.raises(WorkspaceNotFoundError):
            await service.vector_delete(CONTEXT_A, target, file_ids=['file-b'])
        with pytest.raises(WorkspaceNotFoundError):
            await service.vector_list(CONTEXT_A, target)

    # Deleting KB refuses ingestion writes (for_write=True) while still allowing vector cleanup deletes.
    with pytest.raises(WorkspaceNotFoundError):
        await service.vector_upsert(CONTEXT_A, 'kb-deleting', [[0.1, 0.2]], ['chunk-x'])
    assert 'kb-deleting' not in vdb.records
    assert await service.vector_delete(CONTEXT_A, 'col-deleting', file_ids=['file-a']) == 1


@pytest.mark.asyncio
async def test_vector_upsert_validates_lengths_and_storage_mode_contracts(rag_env):
    service = rag_env.service
    vdb = rag_env.ap.vector_db_mgr

    with pytest.raises(ValueError, match='vectors and ids'):
        await service.vector_upsert(CONTEXT_A, 'kb-a', [[0.1]], ['id1', 'id2'])
    with pytest.raises(ValueError, match='metadata and ids'):
        await service.vector_upsert(CONTEXT_A, 'kb-a', [[0.1], [0.2]], ['id1', 'id2'], metadata=[{'file_id': 'f1'}])
    with pytest.raises(ValueError, match='documents and ids'):
        await service.vector_upsert(CONTEXT_A, 'kb-a', [[0.1], [0.2]], ['id1', 'id2'], documents=['only-one'])
    with pytest.raises(ValueError, match='requires embeddings'):
        await service.vector_upsert(CONTEXT_A, 'kb-a', None, ['id1'], documents=['text only'])
    with pytest.raises(ValueError, match='cannot store embeddings'):
        await service.vector_upsert(
            CONTEXT_A,
            'kb-fulltext',
            [[0.1, 0.2]],
            ['id1'],
            metadata=[{'file_id': 'file-a'}],
            documents=['doc'],
        )
    with pytest.raises(ValueError, match='requires documents and file metadata'):
        await service.vector_upsert(CONTEXT_A, 'kb-fulltext', None, ['id1'], documents=['doc'])

    assert vdb.records == {}


@pytest.mark.asyncio
async def test_vector_upsert_search_list_and_delete_round_trip(rag_env):
    service = rag_env.service
    vdb = rag_env.ap.vector_db_mgr

    await service.vector_upsert(
        CONTEXT_A,
        'col-a',
        [[0.1, 0.2], [0.3, 0.4], [0.5, 0.6]],
        ['c1', 'c2', 'c3'],
        metadata=[
            {'file_id': 'file-a', 'status': 'active'},
            {'file_id': 'file-a', 'status': 'stale'},
            {'file_id': 'file-other', 'status': 'active'},
        ],
        documents=['first', 'second', 'third'],
    )

    hits = await service.vector_search(
        CONTEXT_A,
        'kb-a',
        [0.1, 0.2],
        7,
        filters={'file_id': 'file-a'},
        search_type='hybrid',
        query_text='first',
        vector_weight=0.7,
    )
    assert [item['id'] for item in hits] == ['c1', 'c2']
    assert vdb.last_search_args == {
        'execution_context': CONTEXT_A,
        'knowledge_base_uuid': 'kb-a',
        'query_vector': [0.1, 0.2],
        'limit': 7,
        'filter': {'file_id': 'file-a'},
        'search_type': 'hybrid',
        'query_text': 'first',
        'vector_weight': 0.7,
    }

    items, total = await service.vector_list(CONTEXT_A, 'col-a', filters={'status': 'active'}, limit=1, offset=1)
    assert total == 2
    assert [item['id'] for item in items] == ['c3']
    assert vdb.last_list_args['limit'] == 1
    assert vdb.last_list_args['offset'] == 1

    # No-op delete with neither file_ids nor filters leaves records untouched.
    assert await service.vector_delete(CONTEXT_A, 'kb-a') == 0
    assert len(vdb.records['kb-a']) == 3

    assert await service.vector_delete(CONTEXT_A, 'kb-a', filters={'status': 'stale'}) == 1
    assert [item['id'] for item in vdb.records['kb-a']] == ['c1', 'c3']

    assert await service.vector_delete(CONTEXT_A, 'col-a', file_ids=['file-a']) == 1
    assert [item['id'] for item in vdb.records['kb-a']] == ['c3']


@pytest.mark.asyncio
async def test_get_file_stream_enforces_real_ownership_normalization_and_missing_bytes(rag_env):
    service = rag_env.service

    assert await service.get_file_stream(CONTEXT_A, rag_env.doc_key_a) == b'content-a'

    # Dot-segment path normalizes to the stored canonical key.
    prefix, tail = rag_env.doc_key_a.rsplit('/', 1)
    assert await service.get_file_stream(CONTEXT_A, f'{prefix}/./{tail}') == b'content-a'

    # Owned DB record whose underlying object is absent returns empty bytes.
    assert await service.get_file_stream(CONTEXT_A, rag_env.missing_key_a) == b''

    # Workspace A cannot stream Workspace B's file or an unowned path.
    with pytest.raises(WorkspaceNotFoundError):
        await service.get_file_stream(CONTEXT_A, rag_env.doc_key_b)
    with pytest.raises(WorkspaceNotFoundError):
        await service.get_file_stream(CONTEXT_A, 'knowledge/files/unregistered.pdf')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'storage_path',
    [
        '',
        '../secret.txt',
        '/etc/passwd',
        'knowledge/../../../etc/passwd',
        '..\\secret.txt',
        'nested\\..\\secret.txt',
        '%2e%2e/secret.txt',
        'nested/%2e%2e/secret.txt',
        'C:\\secret.txt',
        'safe/\x00file.txt',
    ],
)
async def test_get_file_stream_rejects_unsafe_paths(rag_env, storage_path: str):
    with pytest.raises(ValueError, match='Invalid storage path'):
        await rag_env.service.get_file_stream(CONTEXT_A, storage_path)


@pytest.mark.asyncio
async def test_get_file_stream_artifact_path_checks_plugin_ownership_and_midread_rebind(rag_env):
    service = rag_env.service

    # Requires matching knowledge_engine_plugin_id and owning workspace.
    assert await service.get_file_stream(CONTEXT_A, 'artifact:file-art-a', plugin_id='acme/engine-a') == (
        b'artifact-bytes-a'
    )
    with pytest.raises(WorkspaceNotFoundError):
        await service.get_file_stream(CONTEXT_A, 'artifact:file-art-a')
    with pytest.raises(WorkspaceNotFoundError):
        await service.get_file_stream(CONTEXT_A, 'artifact:file-art-a', plugin_id='acme/wrong-engine')
    with pytest.raises(WorkspaceNotFoundError):
        await service.get_file_stream(CONTEXT_A, 'artifact:file-b', plugin_id='acme/engine-b')

    # If the file's artifact binding changes during IO, fail closed without returning stale bytes.
    async def rebind_midread() -> None:
        async with rag_env.engine.begin() as conn:
            await conn.execute(
                sqlalchemy.update(File).where(File.uuid == 'file-art-a').values(artifact_id='art-rotated')
            )

    rag_env.ap.artifact_service.on_read = rebind_midread
    with pytest.raises(WorkspaceNotFoundError):
        await service.get_file_stream(CONTEXT_A, 'artifact:file-art-a', plugin_id='acme/engine-a')
