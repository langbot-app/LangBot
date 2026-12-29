"""An aborted provider edit must not change what an attached model uses."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.provider import ModelProviderService
from langbot.pkg.entity.persistence import model
from langbot.pkg.provider.modelmgr.modelmgr import ModelManager
from langbot.pkg.provider.modelmgr.requester import ProviderAPIRequester
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage

pytestmark = pytest.mark.daily_semantic


class LocalRequester(ProviderAPIRequester):
    async def invoke_llm(self, *args, **kwargs):
        raise AssertionError('An edit must not invoke the model')

    async def aclose(self):
        self.ap.closed.append(self)


@pytest.mark.contract('semantic_committed_provider')
@semantic_examples
@given(
    kind=st.sampled_from(['llm', 'embedding', 'rerank', 'asr', 'tts']),
    names=st.lists(st.sampled_from(['One', 'Two', '三', 'primary']), min_size=1, max_size=5),
)
@example(kind='llm', names=['Draft'])
@example(kind='tts', names=['Draft', 'primary'])
async def test_aborted_provider_batch_keeps_previous_requester_until_retry_commits(kind, names):
    entity = {
        'llm': model.LLMModel,
        'embedding': model.EmbeddingModel,
        'rerank': model.RerankModel,
        'asr': model.ASRModel,
        'tts': model.TTSModel,
    }[kind]
    async with storage(model.ModelProvider, entity) as db:
        ap = SimpleNamespace(persistence_mgr=db, logger=Mock(), instance_config=SimpleNamespace(data={}), closed=[])
        context = ExecutionContext('local', 'shop', 1)
        ap.workspace_service = SimpleNamespace(get_execution_binding=AsyncMock(return_value=context))
        manager = ap.model_mgr = ModelManager(ap)
        manager.requester_dict['local'] = LocalRequester
        service = ModelProviderService(ap)
        try:
            await db.execute_async(
                sa.insert(model.ModelProvider).values(
                    uuid='main',
                    workspace_uuid='shop',
                    name='primary',
                    requester='local',
                    base_url='https://local.invalid',
                )
            )
            await manager.reload_provider(context, 'main')
            old = await manager.get_provider_by_uuid(context, 'main')
            row = entity(uuid='invoice', workspace_uuid='shop', provider_uuid='main', name='Invoice')
            attached = await getattr(manager, f'load_{kind}_model_with_provider')(context, row, old)
            await getattr(manager, f'cache_{kind}_model')(context, attached)
            original = await service.get_provider(context, 'main')

            async def edit(abort):
                async with db.tenant_uow('shop'):
                    for name in names:
                        await service.update_provider(context, 'main', {'name': name})
                    if abort:
                        raise RuntimeError('cancel batch')
                    assert attached.provider is old and ap.closed == []

            with pytest.raises(RuntimeError, match='cancel batch'):
                await edit(True)
            assert await service.get_provider(context, 'main') == original
            assert (await manager.get_provider_by_uuid(context, 'main')).provider_entity.name == original['name']
            assert attached.provider is old and ap.closed == []

            await edit(False)
            await asyncio.gather(*tuple(service._pending_reloads.values()), return_exceptions=True)
            current = await manager.get_provider_by_uuid(context, 'main')
            saved = await service.get_provider(context, 'main')
            assert attached.provider is current and current is not old
            assert current.provider_entity.name == saved['name'] == names[-1]
            assert current.provider_entity.config_revision == saved['config_revision'] != original['config_revision']
            assert ap.closed == [old.requester]
        finally:
            await manager.shutdown()
