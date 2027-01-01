"""A real model catalog with an offline requester for service and transaction tests."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.model import (
    ASRModelsService,
    EmbeddingModelsService,
    LLMModelsService,
    RerankModelsService,
    TTSModelsService,
)
from langbot.pkg.api.http.service.provider import ModelProviderService
from langbot.pkg.entity.persistence.model import (
    ASRModel,
    CodexCredential,
    EmbeddingModel,
    LLMModel,
    ModelProvider,
    RerankModel,
    TTSModel,
)
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.provider.modelmgr.modelmgr import ModelManager
from langbot.pkg.provider.modelmgr.requester import ProviderAPIRequester

CTX = ExecutionContext('instance', 'studio', 1)
FAMILIES = [
    (LLMModelsService, 'llm', LLMModel),
    (EmbeddingModelsService, 'embedding', EmbeddingModel),
    (RerankModelsService, 'rerank', RerankModel),
    (ASRModelsService, 'asr', ASRModel),
    (TTSModelsService, 'tts', TTSModel),
]


class LocalRequester(ProviderAPIRequester):
    async def invoke_llm(self, *args, **kwargs):
        raise AssertionError('Catalog operations must not call a model')

    async def aclose(self):
        self.ap.closed.append(self)


async def _binding(workspace_uuid, *, expected_generation=None):
    return ExecutionContext(CTX.instance_uuid, workspace_uuid, expected_generation or 1)


@pytest.fixture(name='catalog')
async def model_catalog():
    async with open_catalog('sqlite+aiosqlite://') as app:
        yield app


@asynccontextmanager
async def open_catalog(url, **engine_options):
    engine = create_async_engine(url, **engine_options)
    ap = SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(data={}),
        closed=[],
        workspace_service=SimpleNamespace(get_execution_binding=_binding),
    )
    db = ap.persistence_mgr = PersistenceManager(ap)
    db.db = SimpleNamespace(get_engine=lambda: engine)
    manager = ap.model_mgr = ModelManager(ap)
    manager.requester_dict['local'] = LocalRequester
    manager.requester_components = [SimpleNamespace(metadata=SimpleNamespace(name='local'), spec={})]
    ap.provider_service = ModelProviderService(ap)
    try:
        async with engine.begin() as conn:
            for table in (ModelProvider, CodexCredential, *(cls for _, _, cls in FAMILIES)):
                await conn.run_sync(table.__table__.create)
        yield ap
    finally:
        await manager.shutdown()
        await engine.dispose()
