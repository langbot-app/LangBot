"""Reconcile provider edits, model references and committed runtime state."""

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.config_revision import ConfigConflict
from langbot.pkg.api.http.service.model import LLMModelsService
from langbot.pkg.api.http.service.provider import ModelProviderService
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.model import (
    ASRModel,
    CodexCredential,
    EmbeddingModel,
    LLMModel,
    ModelProvider,
    RerankModel,
    TTSModel,
)
from langbot.pkg.provider.modelmgr.modelmgr import ModelManager
from langbot.pkg.provider.modelmgr.requester import ProviderAPIRequester
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage

pytestmark = pytest.mark.daily_semantic
TYPES = {'llm': LLMModel, 'embedding': EmbeddingModel, 'rerank': RerankModel, 'asr': ASRModel, 'tts': TTSModel}
SCOPES = {'primary': 'shop', 'backup': 'shop', 'neighbor': 'office'}
local_provider = st.sampled_from(('primary', 'backup'))
model_type = st.sampled_from(list(TYPES))


class LocalRequester(ProviderAPIRequester):
    async def invoke_llm(self, *args, **kwargs):
        raise AssertionError('Catalog operations must not call a model')

    async def aclose(self):
        self.ap.closed.append(self)


async def _binding(workspace, **kwargs):
    return ExecutionContext(instance_uuid='local', workspace_uuid=workspace, placement_generation=1)


@asynccontextmanager
async def _catalog(models, *, path=None):
    reopening = path is not None and path.exists()
    async with storage(ModelProvider, CodexCredential, WorkspaceMetadata, *TYPES.values(), path=path) as db:
        ap = SimpleNamespace(
            persistence_mgr=db,
            instance_config=SimpleNamespace(data={'space': {'disable_models_service': True}}),
            workspace_service=SimpleNamespace(get_execution_binding=_binding),
            closed=[],
            logger=Mock(),
        )
        manager = ap.model_mgr = ModelManager(ap)
        manager.requester_dict['local'] = LocalRequester
        manager.requester_dict['space-chat-completions'] = LocalRequester
        ap.provider_service = ModelProviderService(ap)
        ap.llm_model_service = LLMModelsService(ap)
        try:
            if reopening:
                assert not models, 'A restart must not seed any rows'
                await manager.load_models_from_db()
                yield ap
                return
            for provider, workspace in SCOPES.items():
                await db.execute_async(
                    sa.insert(ModelProvider).values(
                        uuid=provider,
                        workspace_uuid=workspace,
                        name=provider,
                        requester='local',
                        base_url=f'https://{provider}.invalid',
                        api_keys=[],
                    )
                )
                await manager.reload_provider(workspace, provider)
            for key, (provider, kind) in models.items():
                workspace = SCOPES[provider]
                row = dict(uuid=key, workspace_uuid=workspace, provider_uuid=provider, name=key)
                await db.execute_async(sa.insert(TYPES[kind]).values(**row))
                runtime = await manager.get_provider_by_uuid(workspace, provider)
                model = await getattr(manager, f'load_{kind}_model_with_provider')(
                    workspace, TYPES[kind](**row), runtime
                )
                await getattr(manager, f'cache_{kind}_model')(workspace, model)
            yield ap
        finally:
            await manager.shutdown()


def _cached_models(manager):
    return {
        (kind, model.model_entity.uuid): model.provider
        for kind in TYPES
        for model in getattr(manager, f'{kind}_model_dict').values()
    }


@pytest.mark.contract('semantic_provider_cascade')
@semantic_examples
@given(
    assignments=st.lists(st.tuples(local_provider, model_type), max_size=8),
    removals=st.lists(local_provider, min_size=1, max_size=2, unique=True),
)
@example(assignments=[('primary', kind) for kind in TYPES], removals=['backup', 'primary'])
@example(assignments=[('backup', 'asr'), ('primary', 'tts'), ('backup', 'asr')], removals=['backup'])
async def test_batch_removal_rolls_back_then_evicts_exactly_the_committed_models(assignments, removals):
    models = {f'm{i}': pair for i, pair in enumerate([*assignments, ('neighbor', 'llm')])}
    async with _catalog(models) as ap:
        service, manager, db = ap.provider_service, ap.model_mgr, ap.persistence_mgr
        providers = {p: await manager.get_provider_by_uuid(ws, p) for p, ws in SCOPES.items()}

        def check_cache(deleted):
            assert {p.provider_entity.uuid for p in manager.provider_dict.values()} == set(SCOPES) - deleted
            assert _cached_models(manager) == {
                (kind, key): providers[p] for key, (p, kind) in models.items() if p not in deleted
            }
            assert Counter(ap.closed) == Counter(providers[p].requester for p in deleted)

        async def check_rows(deleted):
            visible = await service.get_providers('shop')
            assert {p['uuid'] for p in visible} == {'primary', 'backup'} - deleted
            for kind, table in TYPES.items():
                ids = (await db.execute_async(sa.select(table.uuid))).scalars()
                assert set(ids) == {key for key, (p, k) in models.items() if k == kind and p not in deleted}

        for provider in removals:
            counts = Counter(kind for p, kind in models.values() if p == provider)
            assert await service.get_provider_model_counts('shop', provider) == {
                f'{kind}_count': counts[kind] for kind in TYPES
            }
            if counts:
                with pytest.raises(ValueError, match='models still reference'):
                    await service.delete_provider('shop', provider)

        async def remove_batch(abort):
            async with db.tenant_uow('shop'):
                for p in removals:
                    await service.delete_provider('shop', p, cascade=True)
                    check_cache(set())
                await check_rows(set(removals))
                if abort:
                    raise RuntimeError('cancel imports')

        with pytest.raises(RuntimeError, match='cancel imports'):
            await remove_batch(True)
        await asyncio.gather(*tuple(service._deletion_tasks), return_exceptions=True)
        check_cache(set())
        await check_rows(set())
        await remove_batch(False)
        await asyncio.gather(*tuple(service._deletion_tasks))
        await check_rows(set(removals))
        check_cache(set(removals))


@pytest.mark.contract('semantic_provider_defaults')
@semantic_examples
@given(
    selections=st.lists(st.one_of(local_provider, st.none()), min_size=1, max_size=5),
    deleted=local_provider,
    fallbacks=st.lists(local_provider, unique=True),
)
@example(selections=['backup', None, 'primary'], deleted='primary', fallbacks=['backup'])
@example(selections=['primary', 'backup'], deleted='primary', fallbacks=[])
async def test_default_selection_follows_live_models_without_rewriting_explicit_choices(selections, deleted, fallbacks):
    models = {f'{p}-chat': (p, 'llm') for p in SCOPES}
    schema = [
        {'type': 'llm-model-selector', 'name': 'chat'},
        {'type': 'select-llm-model', 'name': 'selected'},
        {'type': 'model-fallback-selector', 'name': 'route'},
    ]
    async with _catalog(models) as ap:
        service = ap.llm_model_service
        await service.set_starred_model('office', 'neighbor-chat')
        other = 'backup' if deleted == 'primary' else 'primary'
        parameters = {'selected': f'{other}-chat', 'route': {'fallbacks': [f'{p}-chat' for p in fallbacks]}}
        original = deepcopy(parameters)

        async def check(choice):
            expected = deepcopy(original)
            if choice:
                expected['chat'] = expected['route']['primary'] = choice
            assert await service.get_default_model('shop') == choice
            assert await service.apply_default_model('shop', schema, parameters) == expected
            assert parameters == original

        for provider in selections:
            selected = f'{provider}-chat' if provider else None
            await service.set_starred_model('shop', selected)
            await check(selected)
        await ap.provider_service.delete_provider('shop', deleted, cascade=True)
        await check(None if selections[-1] == deleted else selected)
        assert await service.get_default_model('office') == 'neighbor-chat'


@pytest.mark.contract('semantic_provider_revisions')
@semantic_examples
@given(
    kinds=st.lists(model_type, min_size=1, unique=True),
    edits=st.lists(st.tuples(local_provider, st.sampled_from(['Sales', 'Sales 2', '订单'])), min_size=1, max_size=5),
)
@example(kinds=list(TYPES), edits=[('primary', 'A'), ('backup', 'B'), ('primary', 'A')])
async def test_provider_edits_replace_all_attached_models_once_and_refuse_stale_writes(kinds, edits):
    models = {f'{p}-{kind}': (p, kind) for p in SCOPES for kind in kinds}
    async with _catalog(models) as ap:
        manager, service = ap.model_mgr, ap.provider_service
        providers = {p: await manager.get_provider_by_uuid(ws, p) for p, ws in SCOPES.items()}
        retired = []
        for p, name in edits:
            old = providers[p]
            before = (await service.get_provider('shop', p))['config_revision']
            revision = await service.update_provider('shop', p, {'name': name}, expected_revision=before)
            with pytest.raises(ConfigConflict):
                await service.update_provider('shop', p, {'name': 'Stale'}, expected_revision=before)
            current = (await manager.get_provider_by_uuid('shop', p)).provider_entity
            assert revision and revision != before
            assert (current.name, current.config_revision) == (name, revision)
            providers[p] = await manager.get_provider_by_uuid('shop', p)
            retired.append(old.requester)
            assert ap.closed == retired
            assert _cached_models(manager) == {(kind, key): providers[owner] for key, (owner, kind) in models.items()}
