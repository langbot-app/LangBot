from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import sqlalchemy
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.cloud import model_catalog
from langbot.pkg.cloud.model_catalog import (
    SUPPORTED_MODEL_CATEGORIES,
    CloudModelCatalogItem,
    CloudModelCatalogSnapshot,
    CloudModelCatalogSyncService,
    system_model_uuid,
    system_provider_uuid,
)
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.model import ASRModel, TTSModel, EmbeddingModel, LLMModel, ModelProvider
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.workspace.errors import WorkspaceExecutionUnavailableError


pytestmark = pytest.mark.asyncio
INSTANCE_UUID = 'instance-model-catalog'
WORKSPACE_A = '00000000-0000-4000-8000-000000000001'
WORKSPACE_B = '00000000-0000-4000-8000-000000000002'
OWNER_A = '10000000-0000-4000-8000-000000000001'
OWNER_B = '10000000-0000-4000-8000-000000000002'


@pytest.mark.parametrize('category,table', [('tts', TTSModel), ('asr', ASRModel)])
async def test_audio_catalog_create_update_delete_and_voice(tmp_path, category, table):
    assert SUPPORTED_MODEL_CATEGORIES == ('chat', 'embedding', 'rerank', 'tts', 'asr')
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "audio.db"}')
    manager = PersistenceManager(object(), mode=PersistenceMode.CLOUD_RUNTIME)
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    app = SimpleNamespace(persistence_mgr=manager)
    snapshot = _snapshot()
    item = CloudModelCatalogItem(uuid='audio', model_id='audio-test', category=category, default_voice='cosy:alex')
    snapshot = snapshot.model_copy(update={'models': (item,)})
    service = CloudModelCatalogSyncService(app, _CatalogProvider(snapshot), INSTANCE_UUID)
    billing = snapshot.workspaces[0]
    model_uuid = system_model_uuid(WORKSPACE_A, category, 'audio')
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(
                sqlalchemy.insert(Workspace).values(
                    uuid=WORKSPACE_A,
                    instance_uuid=INSTANCE_UUID,
                    name='A',
                    slug='a',
                    source='cloud_projection',
                )
            )
        assert await service._sync_workspace(WORKSPACE_A, snapshot, billing) == {
            'created': 2,
            'updated': 0,
            'deleted': 0,
        }
        assert await service._sync_workspace(WORKSPACE_A, snapshot, billing) == {
            'created': 0,
            'updated': 0,
            'deleted': 0,
        }
        async with manager.tenant_uow(WORKSPACE_A) as uow:
            model = await uow.session.get(table, model_uuid)
            assert model.extra_args == ({'voice': 'cosy:alex'} if category == 'tts' else {})
        item = item.model_copy(update={'model_id': 'renamed', 'default_voice': 'cosy:bella', 'is_featured': True})
        snapshot = snapshot.model_copy(update={'models': (item,)})
        assert await service._sync_workspace(WORKSPACE_A, snapshot, billing) == {
            'created': 0,
            'updated': 1,
            'deleted': 0,
        }
        async with manager.tenant_uow(WORKSPACE_A) as uow:
            model = await uow.session.get(table, model_uuid)
            assert model.name == 'renamed'
            assert model.extra_args == ({'voice': 'cosy:bella'} if category == 'tts' else {})
        item = item.model_copy(update={'default_voice': None})
        snapshot = snapshot.model_copy(update={'models': (item,)})
        await service._sync_workspace(WORKSPACE_A, snapshot, billing)
        async with manager.tenant_uow(WORKSPACE_A) as uow:
            assert (await uow.session.get(table, model_uuid)).extra_args == {}
        snapshot = snapshot.model_copy(update={'models': ()})
        assert await service._sync_workspace(WORKSPACE_A, snapshot, billing) == {
            'created': 0,
            'updated': 0,
            'deleted': 1,
        }
        async with manager.tenant_uow(WORKSPACE_A) as uow:
            assert await uow.session.get(table, model_uuid) is None
    finally:
        await engine.dispose()


class _WorkspaceService:
    """Active Workspaces, counting the tenant validations each caller pays for."""

    def __init__(self, bindings) -> None:
        self.bindings = bindings
        self.validated: list[str] = []

    async def list_active_execution_bindings(self):
        self.validated.extend(binding.workspace_uuid for binding in self.bindings)
        return list(self.bindings)

    async def list_active_execution_workspace_uuids(self) -> list[str]:
        return [binding.workspace_uuid for binding in self.bindings]

    async def get_execution_binding(self, workspace_uuid: str):
        self.validated.append(workspace_uuid)
        return next(binding for binding in self.bindings if binding.workspace_uuid == workspace_uuid)


class _CatalogProvider:
    def __init__(self, snapshot: CloudModelCatalogSnapshot) -> None:
        self.snapshot = snapshot

    async def fetch_model_catalog(self, instance_uuid: str) -> CloudModelCatalogSnapshot:
        assert instance_uuid == INSTANCE_UUID
        return self.snapshot


def _snapshot(
    *,
    key_a: str | None = 'owner-a-key',
    model_id: str = 'gpt-test',
    include_embedding: bool = True,
) -> CloudModelCatalogSnapshot:
    models = [
        {
            'uuid': 'upstream-chat',
            'model_id': model_id,
            'category': 'chat',
            'llm_abilities': ['chat', 'vision'],
            'is_featured': True,
            'featured_order': 7,
        }
    ]
    if include_embedding:
        models.append(
            {
                'uuid': 'upstream-embedding',
                'model_id': 'embedding-test',
                'category': 'embedding',
            }
        )
    return CloudModelCatalogSnapshot.model_validate(
        {
            'instance_uuid': INSTANCE_UUID,
            'generated_at': datetime.now(UTC),
            'base_url': 'https://api.langbot.cloud/v1/',
            'models': models,
            'workspaces': [
                {
                    'workspace_uuid': WORKSPACE_A,
                    'owner_account_uuid': OWNER_A,
                    'api_key': key_a,
                    'credits': 25000,
                },
                {
                    'workspace_uuid': WORKSPACE_B,
                    'owner_account_uuid': OWNER_B,
                    'api_key': 'owner-b-key',
                    'credits': 5000,
                },
            ],
        }
    )


async def test_catalog_ignores_retired_fields_before_validation_and_digest() -> None:
    payload = _snapshot().model_dump(mode='json')
    payload['models'][0]['llm_abilities'] = None

    snapshot = CloudModelCatalogSnapshot.model_validate(payload)

    assert 'llm_abilities' not in snapshot.models[0].model_dump()
    payload['models'][0].update(abilities=['legacy'], llm_abilities=['x', 'x'])
    assert CloudModelCatalogSnapshot.model_validate(payload) == snapshot
    payload['models'][0]['unrelated_unknown_field'] = True
    with pytest.raises(ValueError, match='unrelated_unknown_field'):
        CloudModelCatalogSnapshot.model_validate(payload)


async def test_catalog_reconciles_every_workspace_idempotently_and_tracks_owner_and_downlisting(tmp_path) -> None:
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "model-catalog.db"}')
    manager = PersistenceManager(object(), mode=PersistenceMode.CLOUD_RUNTIME)
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    bindings = [
        SimpleNamespace(instance_uuid=INSTANCE_UUID, workspace_uuid=WORKSPACE_A, placement_generation=1),
        SimpleNamespace(instance_uuid=INSTANCE_UUID, workspace_uuid=WORKSPACE_B, placement_generation=1),
    ]
    workspace_service = _WorkspaceService(bindings)
    reload_counter = _AsyncCounter()
    runtime_reload = SimpleNamespace(refresh_workspace_models=reload_counter)
    app = SimpleNamespace(
        persistence_mgr=manager,
        workspace_service=workspace_service,
        model_mgr=runtime_reload,
        logger=logging.getLogger(__name__),
    )
    provider = _CatalogProvider(_snapshot())
    service = CloudModelCatalogSyncService(app, provider, INSTANCE_UUID)

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(
                sqlalchemy.insert(Workspace),
                [
                    {
                        'uuid': WORKSPACE_A,
                        'instance_uuid': INSTANCE_UUID,
                        'name': 'A',
                        'slug': 'a',
                        'source': 'cloud_projection',
                    },
                    {
                        'uuid': WORKSPACE_B,
                        'instance_uuid': INSTANCE_UUID,
                        'name': 'B',
                        'slug': 'b',
                        'source': 'cloud_projection',
                    },
                ],
            )
            await connection.execute(
                sqlalchemy.insert(ModelProvider).values(
                    uuid='custom-provider',
                    workspace_uuid=WORKSPACE_A,
                    name='Custom',
                    requester='openai-chat-completions',
                    base_url='https://custom.example/v1',
                    api_keys=['custom-key'],
                )
            )
            await connection.execute(
                sqlalchemy.insert(LLMModel).values(
                    uuid='custom-model',
                    workspace_uuid=WORKSPACE_A,
                    name='custom-model',
                    provider_uuid='custom-provider',
                    extra_args={},
                    prefered_ranking=0,
                )
            )

        first = await service.sync_once()
        assert first == {'workspaces': 2, 'created': 6, 'updated': 0, 'deleted': 0}
        assert reload_counter.workspaces == [WORKSPACE_A, WORKSPACE_B]
        assert service.get_workspace_credits(WORKSPACE_A) == 25000
        assert service.get_workspace_credits(WORKSPACE_B) == 5000

        async with engine.connect() as connection:
            providers = (
                await connection.execute(
                    sqlalchemy.select(
                        ModelProvider.uuid,
                        ModelProvider.workspace_uuid,
                        ModelProvider.api_keys,
                    ).where(ModelProvider.requester == 'space-chat-completions')
                )
            ).all()
            assert {item.workspace_uuid for item in providers} == {WORKSPACE_A, WORKSPACE_B}
            assert {item.uuid for item in providers} == {
                system_provider_uuid(WORKSPACE_A),
                system_provider_uuid(WORKSPACE_B),
            }
            assert {item.workspace_uuid: item.api_keys for item in providers} == {
                WORKSPACE_A: ['owner-a-key'],
                WORKSPACE_B: ['owner-b-key'],
            }
            assert await connection.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(LLMModel)) == 3
            assert await connection.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(EmbeddingModel)) == 2

        managed = LLMModel.provider_uuid == system_provider_uuid(WORKSPACE_A)
        custom = dict(context_length=16384, extra_args={'temperature': 0.5}, reasoning_config={'level': 'high'})
        async with engine.begin() as connection:
            await connection.execute(sqlalchemy.update(LLMModel).where(managed).values(**custom))
        second = await service.sync_once()
        assert second == {'workspaces': 2, 'created': 0, 'updated': 0, 'deleted': 0}
        assert reload_counter.workspaces == [WORKSPACE_A, WORKSPACE_B]

        provider.snapshot = _snapshot(
            key_a='new-owner-key',
            model_id='gpt-renamed',
            include_embedding=False,
        )
        third = await service.sync_once()
        assert third == {'workspaces': 2, 'created': 0, 'updated': 3, 'deleted': 2}
        assert reload_counter.workspaces == [WORKSPACE_A, WORKSPACE_B] * 2

        async with engine.connect() as connection:
            provider_a_keys = await connection.scalar(
                sqlalchemy.select(ModelProvider.api_keys).where(ModelProvider.uuid == system_provider_uuid(WORKSPACE_A))
            )
            assert provider_a_keys == ['new-owner-key']
            row = (await connection.execute(sqlalchemy.select(LLMModel.__table__).where(managed))).mappings().one()
            assert all(row[key] == value for key, value in custom.items())
            assert 'abilities' not in row
            system_model_names = (
                (
                    await connection.execute(
                        sqlalchemy.select(LLMModel.name).where(
                            LLMModel.provider_uuid.in_(
                                [system_provider_uuid(WORKSPACE_A), system_provider_uuid(WORKSPACE_B)]
                            )
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert set(system_model_names) == {'gpt-renamed'}
            assert await connection.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(EmbeddingModel)) == 0
            assert (
                await connection.scalar(
                    sqlalchemy.select(sqlalchemy.func.count())
                    .select_from(ModelProvider)
                    .where(ModelProvider.uuid == 'custom-provider')
                )
                == 1
            )
            assert (
                await connection.scalar(
                    sqlalchemy.select(sqlalchemy.func.count())
                    .select_from(LLMModel)
                    .where(LLMModel.uuid == 'custom-model')
                )
                == 1
            )

        provider.snapshot = _snapshot(key_a=None, model_id='gpt-renamed', include_embedding=False)
        fourth = await service.sync_once()
        assert fourth == {'workspaces': 2, 'created': 0, 'updated': 1, 'deleted': 0}
        assert reload_counter.workspaces == [WORKSPACE_A, WORKSPACE_B] * 2 + [WORKSPACE_A]
        async with engine.connect() as connection:
            provider_a_keys = await connection.scalar(
                sqlalchemy.select(ModelProvider.api_keys).where(ModelProvider.uuid == system_provider_uuid(WORKSPACE_A))
            )
            assert provider_a_keys == []
    finally:
        await engine.dispose()


def test_workspace_scoped_ids_are_stable_and_secrets_are_redacted() -> None:
    assert system_provider_uuid(WORKSPACE_A) == system_provider_uuid(WORKSPACE_A)
    assert system_provider_uuid(WORKSPACE_A) != system_provider_uuid(WORKSPACE_B)
    assert system_model_uuid(WORKSPACE_A, 'chat', 'upstream') != system_model_uuid(WORKSPACE_B, 'chat', 'upstream')
    snapshot = _snapshot()
    assert 'owner-a-key' not in repr(snapshot)


async def test_snapshot_must_cover_every_active_workspace() -> None:
    snapshot = _snapshot().model_copy(update={'workspaces': _snapshot().workspaces[:1]})
    app = SimpleNamespace(
        workspace_service=_WorkspaceService([SimpleNamespace(workspace_uuid=ws) for ws in (WORKSPACE_A, WORKSPACE_B)]),
        logger=logging.getLogger(__name__),
    )
    service = CloudModelCatalogSyncService(app, _CatalogProvider(snapshot), INSTANCE_UUID)
    with pytest.raises(ValueError, match='missing billing projections for 1 active Workspaces'):
        await service.sync_once()


async def test_workspace_created_during_startup_gets_models_without_another_directory_change(tmp_path) -> None:
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "model-catalog-new-workspace.db"}')
    manager = PersistenceManager(object(), mode=PersistenceMode.CLOUD_RUNTIME)
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    startup_bindings = [
        SimpleNamespace(instance_uuid=INSTANCE_UUID, workspace_uuid=WORKSPACE_A, placement_generation=1)
    ]
    live_bindings = [
        *startup_bindings,
        SimpleNamespace(instance_uuid=INSTANCE_UUID, workspace_uuid=WORKSPACE_B, placement_generation=1),
    ]

    workspace_service = _WorkspaceService(startup_bindings)
    provisioned = asyncio.Event()

    async def refresh(binding):
        if binding.workspace_uuid == WORKSPACE_B:
            provisioned.set()
        return True

    app = SimpleNamespace(
        persistence_mgr=manager,
        workspace_service=workspace_service,
        model_mgr=SimpleNamespace(refresh_workspace_models=refresh),
        logger=logging.getLogger(__name__),
    )
    service = CloudModelCatalogSyncService(app, _CatalogProvider(_snapshot()), INSTANCE_UUID)
    task = None

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(
                sqlalchemy.insert(Workspace),
                [
                    {
                        'uuid': WORKSPACE_A,
                        'instance_uuid': INSTANCE_UUID,
                        'name': 'A',
                        'slug': 'a',
                        'source': 'cloud_projection',
                    },
                    {
                        'uuid': WORKSPACE_B,
                        'instance_uuid': INSTANCE_UUID,
                        'name': 'B',
                        'slug': 'b',
                        'source': 'cloud_projection',
                    },
                ],
            )

        await service.initialize()
        # The directory consumer added B while the application was being built,
        # when the service was not reachable yet: nobody requests a sync for it.
        workspace_service.bindings = live_bindings
        task = asyncio.create_task(service.run())
        await asyncio.wait_for(provisioned.wait(), timeout=10)

        async with engine.connect() as connection:
            provider_b = await connection.scalar(
                sqlalchemy.select(ModelProvider).where(ModelProvider.uuid == system_provider_uuid(WORKSPACE_B))
            )
        assert provider_b is not None
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()


async def test_catalog_run_wakes_immediately_when_directory_changes() -> None:
    sync_started = asyncio.Event()

    class _WakeService(CloudModelCatalogSyncService):
        async def sync_once(self, *, reload_runtime: bool = True, incremental: bool = False):
            del reload_runtime, incremental
            sync_started.set()
            return {'workspaces': 0, 'created': 0, 'updated': 0, 'deleted': 0}

    app = SimpleNamespace(logger=logging.getLogger(__name__))
    service = _WakeService(app, _CatalogProvider(_snapshot()), INSTANCE_UUID, sync_interval_seconds=3600)
    task = asyncio.create_task(service.run())
    try:
        await asyncio.sleep(0)
        service.request_sync()
        await asyncio.wait_for(sync_started.wait(), timeout=0.2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


class _AsyncCounter:
    def __init__(self) -> None:
        self.calls = 0
        self.workspaces = []

    async def __call__(self, binding) -> bool:
        self.calls += 1
        self.workspaces.append(binding.workspace_uuid)
        return True


async def test_partial_workspace_failure_reloads_already_committed_changes() -> None:
    bindings = [
        SimpleNamespace(workspace_uuid=WORKSPACE_A),
        SimpleNamespace(workspace_uuid=WORKSPACE_B),
    ]
    reload_counter = _AsyncCounter()
    app = SimpleNamespace(
        workspace_service=_WorkspaceService(bindings),
        model_mgr=SimpleNamespace(refresh_workspace_models=reload_counter),
        logger=logging.getLogger(__name__),
    )
    service = CloudModelCatalogSyncService(app, _CatalogProvider(_snapshot()), INSTANCE_UUID)
    calls = 0

    async def sync_workspace(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {'created': 1, 'updated': 0, 'deleted': 0}
        raise RuntimeError('second Workspace failed')

    service._sync_workspace = sync_workspace  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match='second Workspace failed'):
        await service.sync_once()
    assert service.get_workspace_credits(WORKSPACE_A) == 25000
    assert service.get_workspace_credits(WORKSPACE_B) is None
    assert reload_counter.calls == 1


async def test_failed_runtime_reload_is_retried_after_noop_sync() -> None:
    bindings = [SimpleNamespace(workspace_uuid=WORKSPACE_A)]

    class _FlakyReload:
        def __init__(self) -> None:
            self.calls = 0

        async def __call__(self, binding) -> bool:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError('synthetic-secret')
            return True

    runtime_reload = _FlakyReload()
    app = SimpleNamespace(
        workspace_service=_WorkspaceService(bindings),
        model_mgr=SimpleNamespace(refresh_workspace_models=runtime_reload),
        logger=logging.getLogger(__name__),
    )
    service = CloudModelCatalogSyncService(app, _CatalogProvider(_snapshot()), INSTANCE_UUID)
    calls = 0

    async def sync_workspace(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {'created': 1, 'updated': 0, 'deleted': 0}
        return {'created': 0, 'updated': 0, 'deleted': 0}

    service._sync_workspace = sync_workspace  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match='reload failed'):
        await service.sync_once()
    summary = await service.sync_once()
    assert summary == {'workspaces': 1, 'created': 0, 'updated': 0, 'deleted': 0}
    assert runtime_reload.calls == 2


async def test_background_sync_log_redacts_exception_message(caplog) -> None:
    secret = 'owner-secret-api-key'
    attempted = asyncio.Event()

    class _FailingProvider:
        async def fetch_model_catalog(self, instance_uuid: str) -> CloudModelCatalogSnapshot:
            del instance_uuid
            attempted.set()
            raise RuntimeError(f'database parameters include {secret}')

    app = SimpleNamespace(workspace_service=_WorkspaceService([]), logger=logging.getLogger(__name__))
    service = CloudModelCatalogSyncService(app, _FailingProvider(), INSTANCE_UUID)
    service.sync_interval_seconds = 0.001
    task = asyncio.create_task(service.run())
    try:
        await asyncio.wait_for(attempted.wait(), timeout=1)
        await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert secret not in caplog.text
    assert 'Cloud model catalog synchronization failed (RuntimeError)' in caplog.text


async def test_incremental_sync_only_reconciles_workspaces_whose_desired_state_changed() -> None:
    bindings = [
        SimpleNamespace(workspace_uuid=WORKSPACE_A),
        SimpleNamespace(workspace_uuid=WORKSPACE_B),
    ]
    app = SimpleNamespace(
        workspace_service=_WorkspaceService(bindings),
        model_mgr=SimpleNamespace(refresh_workspace_models=_AsyncCounter()),
        logger=logging.getLogger(__name__),
    )
    provider = _CatalogProvider(_snapshot())
    service = CloudModelCatalogSyncService(app, provider, INSTANCE_UUID)
    synced: list[str] = []
    fail_workspace: str | None = None

    async def sync_workspace(workspace_uuid, *_args, **_kwargs):
        if workspace_uuid == fail_workspace:
            raise RuntimeError('reconcile failed')
        synced.append(workspace_uuid)
        return {'created': 0, 'updated': 0, 'deleted': 0}

    service._sync_workspace = sync_workspace  # type: ignore[method-assign]

    await service.sync_once()
    assert synced == [WORKSPACE_A, WORKSPACE_B]

    # Nothing changed: an incremental pass touches no Workspace but still counts them.
    synced.clear()
    summary = await service.sync_once(incremental=True)
    assert synced == []
    assert summary['workspaces'] == 2

    # A key rotation only reconciles the affected Workspace.
    provider.snapshot = _snapshot(key_a='rotated-key')
    await service.sync_once(incremental=True)
    assert synced == [WORKSPACE_A]

    # A catalog change reaches every Workspace.
    synced.clear()
    provider.snapshot = _snapshot(key_a='rotated-key', model_id='gpt-renamed')
    await service.sync_once(incremental=True)
    assert synced == [WORKSPACE_A, WORKSPACE_B]

    # A failed reconcile is retried by the next incremental pass.
    synced.clear()
    provider.snapshot = _snapshot(key_a='second-rotation', model_id='gpt-renamed')
    fail_workspace = WORKSPACE_A
    with pytest.raises(RuntimeError, match='reconcile failed'):
        await service.sync_once(incremental=True)
    fail_workspace = None
    await service.sync_once(incremental=True)
    assert synced == [WORKSPACE_A]

    # A full pass always reconciles every Workspace (drift repair).
    synced.clear()
    await service.sync_once()
    assert synced == [WORKSPACE_A, WORKSPACE_B]


async def test_run_uses_incremental_passes_until_the_full_interval_elapses(monkeypatch) -> None:
    calls: list[bool] = []
    clock = [1000.0]
    monkeypatch.setattr('langbot.pkg.cloud.model_catalog.time.monotonic', lambda: clock[0])

    class _RecordingService(CloudModelCatalogSyncService):
        async def sync_once(self, *, reload_runtime: bool = True, incremental: bool = False):
            calls.append(incremental)
            if not incremental:
                self._last_full_sync_at = clock[0]
            return {'workspaces': 0, 'created': 0, 'updated': 0, 'deleted': 0}

    app = SimpleNamespace(logger=logging.getLogger(__name__))
    service = _RecordingService(app, _CatalogProvider(_snapshot()), INSTANCE_UUID, sync_interval_seconds=3600)
    service._last_full_sync_at = clock[0]
    task = asyncio.create_task(service.run())
    try:
        for _ in range(2):
            service.request_sync()
            for _ in range(5):
                await asyncio.sleep(0)
        clock[0] += 3600
        service.request_sync()
        for _ in range(5):
            await asyncio.sleep(0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert calls == [True, True, False]


@pytest.mark.parametrize('prefetched', [True, False])
async def test_boot_skips_workspaces_whose_persisted_catalog_marker_matches(tmp_path, prefetched, monkeypatch) -> None:
    """A restart must not reload ~50 model rows per Workspace when nothing changed.

    The persisted marker lets boot skip unchanged Workspaces; a changed catalog
    is still applied at boot, and the regular full pass still repairs drift.
    """

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "model-catalog-boot.db"}')
    manager = PersistenceManager(object(), mode=PersistenceMode.CLOUD_RUNTIME)
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    bindings = [
        SimpleNamespace(instance_uuid=INSTANCE_UUID, workspace_uuid=WORKSPACE_A, placement_generation=1),
        SimpleNamespace(instance_uuid=INSTANCE_UUID, workspace_uuid=WORKSPACE_B, placement_generation=1),
    ]
    app = SimpleNamespace(
        persistence_mgr=manager,
        workspace_service=_WorkspaceService(bindings),
        model_mgr=SimpleNamespace(refresh_workspace_models=_AsyncCounter()),
        logger=logging.getLogger(__name__),
    )
    provider = _CatalogProvider(_snapshot())

    def new_process() -> CloudModelCatalogSyncService:
        # A fresh service has no in-memory digests, exactly like a restart.
        return CloudModelCatalogSyncService(app, provider, INSTANCE_UUID)

    chat_model_a = system_model_uuid(WORKSPACE_A, 'chat', 'upstream-chat')

    async def chat_model_names() -> list[str]:
        async with engine.connect() as connection:
            rows = await connection.execute(sqlalchemy.select(LLMModel.name).where(LLMModel.uuid == chat_model_a))
            return list(rows.scalars())

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(
                sqlalchemy.insert(Workspace),
                [
                    {'uuid': ws, 'instance_uuid': INSTANCE_UUID, 'name': ws, 'slug': ws, 'source': 'cloud_projection'}
                    for ws in (WORKSPACE_A, WORKSPACE_B)
                ],
            )

        first_boot = new_process()
        await first_boot.initialize()
        assert await chat_model_names() == ['gpt-test']

        # Reopen SQLite and alternate retired metadata with a clean snapshot.
        # Neither variant should invalidate the marker or rewrite workspace settings.
        settings = dict(context_length=24576, extra_args={'temperature': 0.2}, reasoning_config={'level': 'high'})
        async with engine.begin() as connection:
            await connection.execute(
                sqlalchemy.update(LLMModel).where(LLMModel.uuid == chat_model_a).values(**settings)
            )
        # Python mode preserves the synthetic billing key used by the workspace digest.
        clean = provider.snapshot.model_dump()
        for legacy in (True, False):
            await engine.dispose()
            payload = provider.snapshot.model_dump()
            if legacy:
                payload['models'][0].update(abilities=['vision'], llm_abilities=['func_call'])
            provider.snapshot = CloudModelCatalogSnapshot.model_validate(payload)
            assert provider.snapshot.model_dump() == clean
            restarted = new_process()
            await restarted.initialize()
            assert restarted._applied_digests == first_boot._applied_digests
            assert await restarted.sync_once() == {'workspaces': 2, 'created': 0, 'updated': 0, 'deleted': 0}
            async with engine.connect() as connection:
                saved = (
                    (
                        await connection.execute(
                            sqlalchemy.select(LLMModel.__table__).where(LLMModel.uuid == chat_model_a)
                        )
                    )
                    .mappings()
                    .one()
                )
                assert {k: saved[k] for k in settings} == settings
                assert saved['provider_uuid'] == system_provider_uuid(WORKSPACE_A)
                assert 'abilities' not in saved
                assert await connection.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(LLMModel)) == 2

        # Drift that only a full pass may repair: boot must trust the marker
        # and therefore not even read this Workspace's model rows.
        async with engine.begin() as connection:
            await connection.execute(sqlalchemy.delete(LLMModel).where(LLMModel.uuid == chat_model_a))
        metadata = None
        if prefetched:
            metadata = {
                ws: {model_catalog.APPLIED_CATALOG_MARKER_KEY: first_boot._applied_marker(digest)}
                for ws, digest in first_boot._applied_digests.items()
            }
        second_boot = new_process()
        with monkeypatch.context() as patch:
            if prefetched:
                patch.setattr(manager, 'tenant_uow', lambda *_: pytest.fail('unchanged marker opened another UoW'))
            await second_boot.initialize(startup_metadata=metadata)
        assert await chat_model_names() == []

        full_pass = await second_boot.sync_once(reload_runtime=False)
        assert full_pass['created'] == 1
        assert await chat_model_names() == ['gpt-test']

        # A catalog change is applied at boot even with markers present.
        provider.snapshot = _snapshot(model_id='gpt-test-2')
        third_boot = new_process()
        await third_boot.initialize(startup_metadata=metadata)
        assert await chat_model_names() == ['gpt-test-2']
    finally:
        await engine.dispose()


async def test_runtime_retry_only_refreshes_failed_workspace(caplog):
    bindings = [SimpleNamespace(workspace_uuid=ws) for ws in (WORKSPACE_A, WORKSPACE_B)]
    refreshed = []

    async def refresh(binding):
        refreshed.append(binding.workspace_uuid)
        if len(refreshed) == 1:
            raise RuntimeError('synthetic-secret')
        return True

    async def changed(*args, **kwargs):
        return {'created': 0, 'updated': 1, 'deleted': 0}

    app = SimpleNamespace(
        workspace_service=_WorkspaceService(bindings),
        model_mgr=SimpleNamespace(refresh_workspace_models=refresh),
        logger=logging.getLogger(__name__),
    )
    service = CloudModelCatalogSyncService(app, _CatalogProvider(_snapshot()), INSTANCE_UUID)
    service._sync_workspace = changed
    with caplog.at_level(logging.INFO):
        with pytest.raises(RuntimeError, match='reload failed') as error:
            await service.sync_once()
        await service.sync_once(incremental=True)
    assert refreshed == [WORKSPACE_A, WORKSPACE_B, WORKSPACE_A]
    assert 'synthetic-secret' not in caplog.text + str(error.value)
    assert caplog.text.count('Refreshed runtime models for 1 Workspaces in ') == 2


async def test_incremental_sync_validates_only_the_workspaces_it_writes() -> None:
    workspace_service = _WorkspaceService([SimpleNamespace(workspace_uuid=WORKSPACE_A)])
    app = SimpleNamespace(
        workspace_service=workspace_service,
        model_mgr=SimpleNamespace(refresh_workspace_models=_AsyncCounter()),
        logger=logging.getLogger(__name__),
    )
    service = CloudModelCatalogSyncService(app, _CatalogProvider(_snapshot()), INSTANCE_UUID)

    async def sync_workspace(*_args, **_kwargs):
        return {'created': 1, 'updated': 0, 'deleted': 0}

    service._sync_workspace = sync_workspace  # type: ignore[method-assign]
    await service.sync_once()

    workspace_service.validated.clear()
    workspace_service.bindings.append(SimpleNamespace(workspace_uuid=WORKSPACE_B))
    await service.sync_once(incremental=True)

    assert workspace_service.validated == [WORKSPACE_B]


@pytest.mark.parametrize('incremental', [False, True])
async def test_workspace_created_during_a_long_pass_is_provisioned_before_it_continues(incremental) -> None:
    created = '00000000-0000-4000-8000-000000000003'
    workspace_service = _WorkspaceService([SimpleNamespace(workspace_uuid=ws) for ws in (WORKSPACE_A, WORKSPACE_B)])
    refreshed: list[str] = []

    async def refresh(binding):
        refreshed.append(binding.workspace_uuid)
        return True

    app = SimpleNamespace(
        workspace_service=workspace_service,
        model_mgr=SimpleNamespace(refresh_workspace_models=refresh),
        logger=logging.getLogger(__name__),
    )
    provider = _CatalogProvider(_snapshot())
    service = CloudModelCatalogSyncService(app, provider, INSTANCE_UUID)
    synced: list[str] = []

    async def sync_workspace(workspace_uuid, *_args, **_kwargs):
        synced.append(workspace_uuid)
        if workspace_uuid == WORKSPACE_A and created not in synced:
            # The directory consumer commits a new Workspace and wakes the loop.
            workspace_service.bindings.append(SimpleNamespace(workspace_uuid=created))
            payload = provider.snapshot.model_dump()
            payload['workspaces'] = [*payload['workspaces'], {'workspace_uuid': created, 'api_key': 'key-c'}]
            provider.snapshot = CloudModelCatalogSnapshot.model_validate(payload)
            service.request_sync()
        return {'created': 1, 'updated': 0, 'deleted': 0}

    service._sync_workspace = sync_workspace  # type: ignore[method-assign]
    await service.sync_once(incremental=incremental)

    assert synced == [WORKSPACE_A, created, WORKSPACE_B]
    # Validating every Workspace up front would delay the new one.
    assert workspace_service.validated == [WORKSPACE_A, created, WORKSPACE_B]
    assert sorted(refreshed) == [WORKSPACE_A, WORKSPACE_B, created]
    # The request may also carry changes to known Workspaces, so a pass follows,
    # and it does not provision the new Workspace a second time.
    assert service._sync_requested.is_set()
    service._sync_requested.clear()
    synced.clear()
    await service.sync_once(incremental=True)
    assert synced == []


async def test_failed_provisioning_does_not_abort_the_pass_it_interrupts(caplog) -> None:
    created = '00000000-0000-4000-8000-000000000003'
    workspace_service = _WorkspaceService([SimpleNamespace(workspace_uuid=ws) for ws in (WORKSPACE_A, WORKSPACE_B)])
    app = SimpleNamespace(
        workspace_service=workspace_service,
        model_mgr=SimpleNamespace(refresh_workspace_models=_AsyncCounter()),
        logger=logging.getLogger(__name__),
    )
    provider = _CatalogProvider(_snapshot())
    service = CloudModelCatalogSyncService(app, provider, INSTANCE_UUID)
    synced: list[str] = []

    async def fail_fetch(_instance_uuid):
        raise RuntimeError('synthetic-secret')

    async def sync_workspace(workspace_uuid, *_args, **_kwargs):
        synced.append(workspace_uuid)
        if workspace_uuid == WORKSPACE_A:
            workspace_service.bindings.append(SimpleNamespace(workspace_uuid=created))
            provider.fetch_model_catalog = fail_fetch
            service.request_sync()
        return {'created': 0, 'updated': 0, 'deleted': 0}

    service._sync_workspace = sync_workspace  # type: ignore[method-assign]
    await service.sync_once()

    assert synced == [WORKSPACE_A, WORKSPACE_B]
    assert service._sync_requested.is_set()
    assert 'synthetic-secret' not in caplog.text


@pytest.mark.parametrize('stale_call', ['binding', 'listing'])
async def test_new_workspace_skipped_while_projection_is_stale_is_retried(monkeypatch, stale_call) -> None:
    monkeypatch.setattr(model_catalog, '_UNAVAILABLE_RETRY_SECONDS', 0.01, raising=False)
    provisioned = asyncio.Event()

    class _StaleOnce(_WorkspaceService):
        stale = True

        def _check(self, call: str) -> None:
            if call == stale_call and self.stale:
                self.stale = False
                raise WorkspaceExecutionUnavailableError('Cloud directory projection is stale')

        async def list_active_execution_workspace_uuids(self) -> list[str]:
            self._check('listing')
            return await super().list_active_execution_workspace_uuids()

        async def get_execution_binding(self, workspace_uuid: str):
            self._check('binding')
            return await super().get_execution_binding(workspace_uuid)

    class _Service(CloudModelCatalogSyncService):
        async def _reconcile_workspace(self, workspace_uuid, snapshot, billing, desired_digest, **kwargs):
            self._applied_digests[workspace_uuid] = desired_digest
            provisioned.set()
            return {'created': 0, 'updated': 0, 'deleted': 0}

    workspaces = _StaleOnce(
        [SimpleNamespace(instance_uuid=INSTANCE_UUID, workspace_uuid=WORKSPACE_A, placement_generation=1)]
    )
    app = SimpleNamespace(workspace_service=workspaces, logger=logging.getLogger(__name__))
    service = _Service(app, _CatalogProvider(_snapshot()), INSTANCE_UUID, sync_interval_seconds=3600)
    service._last_full_sync_at = time.monotonic()
    task = asyncio.create_task(service.run())
    try:
        # One request only, as after startup: nothing asks again afterwards.
        service.request_sync()
        await asyncio.wait_for(provisioned.wait(), timeout=2)
        await asyncio.sleep(0)
        assert service._retry_delay_seconds is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_unavailable_workspace_retry_backs_off_to_the_regular_interval() -> None:
    service = CloudModelCatalogSyncService(
        SimpleNamespace(), _CatalogProvider(_snapshot()), INSTANCE_UUID, sync_interval_seconds=50
    )
    delays = []
    for _ in range(4):
        service._schedule_retry(True)
        delays.append(service._retry_delay_seconds)
    assert delays == [15, 30, 50, 50]
    service._schedule_retry(False)
    assert service._retry_delay_seconds is None
