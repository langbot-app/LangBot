from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.api.http.service.pipeline import PipelineService
from langbot.pkg.api.http.service.provider import ModelProviderService
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


WORKSPACE = 'workspace-fixture'


class _ScalarResult:
    def __init__(self, values):
        self._values = values

    def scalars(self):
        return self

    def all(self):
        return self._values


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
    pipelines = [SimpleNamespace(uuid='pipeline-a'), SimpleNamespace(uuid='pipeline-b')]
    agents = [
        SimpleNamespace(uuid='agent-a', kind='agent', supported_event_patterns=['message.received']),
        SimpleNamespace(uuid='agent-b', kind='agent', supported_event_patterns=['*']),
    ]
    calls = []

    async def execute(statement):
        calls.append(statement)
        table_name = statement.get_final_froms()[0].name
        return _ScalarResult(pipelines if table_name == 'legacy_pipelines' else agents)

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


@pytest.mark.asyncio
async def test_default_pipeline_config_preserves_template_without_runner():
    service = PipelineService(SimpleNamespace(runner_registry=None))

    config = await service.get_default_pipeline_config(WORKSPACE)

    assert isinstance(config, dict)
    assert 'ai' in config
    assert 'runner' in config['ai']
