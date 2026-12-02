from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.api.http.service.pipeline import PipelineService
from langbot.pkg.api.http.service.provider import ModelProviderService
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


WORKSPACE = 'workspace-fixture'


@pytest.mark.asyncio
async def test_provider_model_counts_keep_values_and_use_one_query():
    row = SimpleNamespace(llm_count=3, embedding_count=2, rerank_count=1, asr_count=4, tts_count=5)
    result = SimpleNamespace(first=lambda: row)
    persistence = SimpleNamespace(execute_async=AsyncMock(return_value=result))
    service = ModelProviderService(SimpleNamespace(persistence_mgr=persistence))

    counts = await service.get_provider_model_counts(WORKSPACE, 'provider-fixture')

    assert counts == {'llm_count': 3, 'embedding_count': 2, 'rerank_count': 1, 'asr_count': 4, 'tts_count': 5}
    persistence.execute_async.assert_awaited_once()


@pytest.mark.asyncio
async def test_provider_model_counts_missing_provider_is_still_an_error():
    result = SimpleNamespace(first=lambda: None)
    persistence = SimpleNamespace(execute_async=AsyncMock(return_value=result))
    service = ModelProviderService(SimpleNamespace(persistence_mgr=persistence))

    with pytest.raises(WorkspaceNotFoundError, match='Provider not found'):
        await service.get_provider_model_counts(WORKSPACE, 'missing-provider')


@pytest.mark.asyncio
async def test_event_binding_normalization_batches_pipeline_and_agent_reads():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        async with engine.begin() as conn:
            await conn.run_sync(LegacyPipeline.__table__.create)
            await conn.run_sync(Agent.__table__.create)
            await conn.execute(
                sa.insert(LegacyPipeline),
                [
                    {
                        'uuid': 'pipeline-a',
                        'workspace_uuid': WORKSPACE,
                        'name': 'Pipeline A',
                        'description': '',
                        'for_version': '4.0',
                        'stages': [],
                        'config': {},
                        'is_default': False,
                    },
                    {
                        'uuid': 'pipeline-b',
                        'workspace_uuid': WORKSPACE,
                        'name': 'Pipeline B',
                        'description': '',
                        'for_version': '4.0',
                        'stages': [],
                        'config': {},
                        'is_default': False,
                    },
                ],
            )
            await conn.execute(
                sa.insert(Agent),
                [
                    {
                        'uuid': 'agent-a',
                        'workspace_uuid': WORKSPACE,
                        'name': 'Agent A',
                        'kind': 'agent',
                        'supported_event_patterns': ['message.received'],
                        'config': {},
                    },
                    {
                        'uuid': 'agent-b',
                        'workspace_uuid': WORKSPACE,
                        'name': 'Agent B',
                        'kind': 'agent',
                        'supported_event_patterns': ['*'],
                        'config': {},
                    },
                ],
            )

        calls = []

        async def execute(statement):
            calls.append(statement)
            async with engine.connect() as conn:
                return await conn.execute(statement)

        service = BotService(SimpleNamespace(persistence_mgr=SimpleNamespace(execute_async=execute)))
        bindings = [
            {'id': 'p-a', 'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': 'pipeline-a'},
            {'id': 'p-b', 'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': 'pipeline-b'},
            {'id': 'a-a', 'event_pattern': 'message.received', 'target_type': 'agent', 'target_uuid': 'agent-a'},
            {'id': 'a-b', 'event_pattern': 'message.received', 'target_type': 'agent', 'target_uuid': 'agent-b'},
        ]

        normalized = await service._normalize_event_bindings(WORKSPACE, bindings)

        assert [item['target_uuid'] for item in normalized] == [
            'pipeline-a',
            'pipeline-b',
            'agent-a',
            'agent-b',
        ]
        assert len(calls) == 2

        with pytest.raises(ValueError, match='Pipeline not found'):
            await service._normalize_event_bindings(
                WORKSPACE,
                [{'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': 'missing-pipeline'}],
            )
        with pytest.raises(ValueError, match='Agent does not support this event pattern'):
            await service._normalize_event_bindings(
                WORKSPACE,
                [{'event_pattern': 'group.member_joined', 'target_type': 'agent', 'target_uuid': 'agent-a'}],
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_default_pipeline_config_preserves_template_without_runner():
    service = PipelineService(SimpleNamespace(runner_registry=None))

    config = await service.get_default_pipeline_config(WORKSPACE)

    assert isinstance(config, dict)
    assert 'ai' in config
    assert 'runner' in config['ai']
