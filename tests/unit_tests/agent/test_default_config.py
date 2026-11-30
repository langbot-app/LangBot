"""Characterization tests for RunnerDefaultConfigService."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner.default_config import RunnerDefaultConfigService
from langbot.pkg.agent.runner.descriptor import RunnerDescriptor
from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.context import (
    ExecutionContext,
    PrincipalContext,
    PrincipalType,
    RequestContext,
    WorkspaceContext,
)
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline


RUNNER_ID = 'plugin:langbot-team/LocalAgent/default'


def _make_descriptor(config_schema: list[dict] | None) -> RunnerDescriptor:
    return RunnerDescriptor(
        usages=['agent'],
        id=RUNNER_ID,
        source='plugin',
        label={'en_US': 'LocalAgent'},
        plugin_author='langbot-team',
        plugin_name='LocalAgent',
        runner_name='default',
        config_schema=config_schema or [],
    )


def _make_app(
    *,
    descriptor: RunnerDescriptor | None = None,
    registry_error: Exception | None = None,
    has_registry: bool = True,
    has_logger: bool = True,
    db_engine=None,
):
    if not has_registry:
        runner_registry = None
    else:
        runner_registry = SimpleNamespace(
            get=AsyncMock(side_effect=registry_error) if registry_error else AsyncMock(return_value=descriptor)
        )

    updates: list[tuple[object, str, dict]] = []

    async def record_update(context, pipeline_uuid, payload):
        updates.append((context, pipeline_uuid, copy.deepcopy(payload)))

    ap = SimpleNamespace(
        runner_registry=runner_registry,
        logger=Mock() if has_logger else None,
        pipeline_service=SimpleNamespace(update_pipeline=AsyncMock(side_effect=record_update)),
    )

    if db_engine is not None:

        async def execute_async(statement):
            async with db_engine.connect() as conn:
                result = await conn.execute(statement)
                await conn.commit()
                return result

        ap.persistence_mgr = SimpleNamespace(execute_async=execute_async)
    else:
        ap.persistence_mgr = SimpleNamespace(execute_async=AsyncMock())

    return ap, updates


@pytest.fixture
async def pipeline_db(tmp_path):
    """Real SQLite table backing LegacyPipeline Core queries (matching PersistenceManager.execute_async)."""
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "default_config.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[LegacyPipeline.__table__]))
    try:
        yield engine
    finally:
        await engine.dispose()


async def _insert_pipeline(
    engine,
    *,
    uuid: str,
    workspace_uuid: str,
    is_default: bool,
    config: dict,
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            sa.insert(LegacyPipeline).values(
                uuid=uuid,
                workspace_uuid=workspace_uuid,
                name=f'pipeline-{uuid}',
                description='test pipeline',
                for_version='4.11.0',
                is_default=is_default,
                stages=[],
                config=config,
                extensions_preferences={},
            )
        )


# ---------------------------------------------------------------------------
# _get_runner_descriptor characterization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_runner_descriptor_missing_registry_returns_none():
    ap, _ = _make_app(has_registry=False)
    service = RunnerDefaultConfigService(ap)
    assert await service._get_runner_descriptor('ws-1', RUNNER_ID) is None

    # Also handles an Application object without a runner_registry attribute at all.
    bare_service = RunnerDefaultConfigService(SimpleNamespace())
    assert await bare_service._get_runner_descriptor('ws-1', RUNNER_ID) is None


@pytest.mark.asyncio
async def test_get_runner_descriptor_swallows_registry_error_and_logs_warning():
    ap_with_logger, _ = _make_app(registry_error=RuntimeError('runtime offline'), has_logger=True)
    service = RunnerDefaultConfigService(ap_with_logger)

    assert await service._get_runner_descriptor('ws-1', RUNNER_ID) is None
    ap_with_logger.runner_registry.get.assert_awaited_once_with('ws-1', RUNNER_ID, bound_plugins=None)
    ap_with_logger.logger.warning.assert_called_once()
    assert 'runtime offline' in ap_with_logger.logger.warning.call_args.args[0]

    # When logger is absent/None, registry error still returns None without crashing.
    ap_no_logger, _ = _make_app(registry_error=RuntimeError('no logger error'), has_logger=False)
    service_no_logger = RunnerDefaultConfigService(ap_no_logger)
    assert await service_no_logger._get_runner_descriptor('ws-1', RUNNER_ID) is None


# ---------------------------------------------------------------------------
# set_pipeline_llm_model_if_empty characterization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid_config', [None, [], 'not-a-dict', 42])
async def test_set_pipeline_llm_model_if_empty_rejects_non_dict_config(invalid_config):
    descriptor = _make_descriptor([{'name': 'model', 'type': 'model-fallback-selector'}])
    ap, updates = _make_app(descriptor=descriptor)
    service = RunnerDefaultConfigService(ap)
    pipeline = SimpleNamespace(uuid='pipe-1', config=invalid_config)

    assert await service.set_pipeline_llm_model_if_empty('ws-1', pipeline, 'model-uuid-1') is False
    ap.runner_registry.get.assert_not_awaited()
    assert updates == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'config',
    [
        {},
        {'ai': {}},
        {'ai': {'runner': {}}},
        {'ai': {'runner': {'id': ''}}},
        {'ai': {'runner': {'id': 123}}},
        {'ai': {'local-agent': {'model': {'primary': '', 'fallbacks': []}}}},
    ],
)
async def test_set_pipeline_llm_model_if_empty_returns_false_without_runner_id(config):
    descriptor = _make_descriptor([{'name': 'model', 'type': 'model-fallback-selector'}])
    ap, updates = _make_app(descriptor=descriptor)
    service = RunnerDefaultConfigService(ap)
    pipeline = SimpleNamespace(uuid='pipe-1', config=copy.deepcopy(config))

    assert await service.set_pipeline_llm_model_if_empty('ws-1', pipeline, 'model-uuid-1') is False
    ap.runner_registry.get.assert_not_awaited()
    assert updates == []


@pytest.mark.asyncio
async def test_set_pipeline_llm_model_if_empty_returns_false_when_descriptor_unavailable():
    ap, updates = _make_app(descriptor=None)
    service = RunnerDefaultConfigService(ap)
    config = {'ai': {'runner': {'id': RUNNER_ID}}}
    pipeline = SimpleNamespace(uuid='pipe-1', config=config)

    assert await service.set_pipeline_llm_model_if_empty('ws-1', pipeline, 'model-uuid-1') is False
    ap.runner_registry.get.assert_awaited_once_with('ws-1', RUNNER_ID, bound_plugins=None)
    assert updates == []
    # Does not fabricate ai.runner_config when descriptor resolution fails.
    assert 'runner_config' not in config['ai']


@pytest.mark.asyncio
async def test_set_pipeline_llm_model_if_empty_initializes_missing_runner_config_for_fallback_selector():
    descriptor = _make_descriptor(
        [
            {'name': 'prompt', 'type': 'prompt-editor'},
            {'name': 'model', 'type': 'model-fallback-selector'},
        ]
    )
    ap, updates = _make_app(descriptor=descriptor)
    service = RunnerDefaultConfigService(ap)
    config = {'ai': {'runner': {'id': RUNNER_ID}}}
    pipeline = SimpleNamespace(uuid='pipe-1', config=config)

    assert await service.set_pipeline_llm_model_if_empty('ws-1', pipeline, 'model-uuid-1') is True
    assert config['ai']['runner_config'][RUNNER_ID] == {
        'model': {'primary': 'model-uuid-1', 'fallbacks': []},
    }
    assert updates == [('ws-1', 'pipe-1', {'config': config})]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('existing_value', 'expected_value'),
    [
        ({'primary': '', 'fallbacks': ['fb-1', 'fb-2']}, {'primary': 'model-new', 'fallbacks': ['fb-1', 'fb-2']}),
        ({'primary': '__none__', 'fallbacks': ['fb-1']}, {'primary': 'model-new', 'fallbacks': ['fb-1']}),
        ({'primary': '__none', 'fallbacks': None}, {'primary': 'model-new', 'fallbacks': []}),
        ({'primary': None, 'fallbacks': 'invalid'}, {'primary': 'model-new', 'fallbacks': []}),
        ('', {'primary': 'model-new', 'fallbacks': []}),
        ('__none__', {'primary': 'model-new', 'fallbacks': []}),
    ],
)
async def test_set_pipeline_llm_model_if_empty_populates_empty_fallback_selector_variants(
    existing_value, expected_value
):
    descriptor = _make_descriptor([{'name': 'model', 'type': 'model-fallback-selector'}])
    ap, updates = _make_app(descriptor=descriptor)
    service = RunnerDefaultConfigService(ap)
    config = {
        'ai': {
            'runner': {'id': RUNNER_ID},
            'runner_config': {RUNNER_ID: {'model': copy.deepcopy(existing_value), 'temperature': 0.5}},
        }
    }
    pipeline = SimpleNamespace(uuid='pipe-1', config=config)

    assert await service.set_pipeline_llm_model_if_empty('ws-1', pipeline, 'model-new') is True
    assert config['ai']['runner_config'][RUNNER_ID]['model'] == expected_value
    assert config['ai']['runner_config'][RUNNER_ID]['temperature'] == 0.5
    assert len(updates) == 1
    assert updates[0][1] == 'pipe-1'
    assert updates[0][2]['config']['ai']['runner_config'][RUNNER_ID]['model'] == expected_value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'existing_value',
    [
        {'primary': 'existing-model', 'fallbacks': ['fb-1']},
        'existing-model-str',
    ],
)
async def test_set_pipeline_llm_model_if_empty_does_not_overwrite_existing_fallback_selector(existing_value):
    descriptor = _make_descriptor([{'name': 'model', 'type': 'model-fallback-selector'}])
    ap, updates = _make_app(descriptor=descriptor)
    service = RunnerDefaultConfigService(ap)
    config = {
        'ai': {
            'runner': {'id': RUNNER_ID},
            'runner_config': {RUNNER_ID: {'model': copy.deepcopy(existing_value)}},
        }
    }
    pipeline = SimpleNamespace(uuid='pipe-1', config=config)

    assert await service.set_pipeline_llm_model_if_empty('ws-1', pipeline, 'model-new') is False
    assert config['ai']['runner_config'][RUNNER_ID]['model'] == existing_value
    assert updates == []


@pytest.mark.asyncio
@pytest.mark.parametrize('selector_type', ['llm-model-selector', 'select-llm-model'])
async def test_set_pipeline_llm_model_if_empty_supports_llm_selector_and_legacy_alias(selector_type):
    descriptor = _make_descriptor([{'name': 'primary_llm', 'type': selector_type}])
    ap, updates = _make_app(descriptor=descriptor)
    service = RunnerDefaultConfigService(ap)
    config = {
        'ai': {
            'runner': {'id': RUNNER_ID},
            'runner_config': {RUNNER_ID: {'primary_llm': '__none__'}},
        }
    }
    pipeline = SimpleNamespace(uuid='pipe-alias', config=config)

    assert await service.set_pipeline_llm_model_if_empty('ws-1', pipeline, 'model-uuid-2') is True
    assert config['ai']['runner_config'][RUNNER_ID]['primary_llm'] == 'model-uuid-2'
    assert updates == [('ws-1', 'pipe-alias', {'config': config})]

    # Second call sees the populated value and is a no-op.
    assert await service.set_pipeline_llm_model_if_empty('ws-1', pipeline, 'model-uuid-3') is False
    assert config['ai']['runner_config'][RUNNER_ID]['primary_llm'] == 'model-uuid-2'
    assert len(updates) == 1


@pytest.mark.asyncio
async def test_set_pipeline_llm_model_if_empty_respects_non_empty_schema_default_and_first_selector_rule():
    # Non-empty schema default prevents overwriting even when runner_config omits the field.
    descriptor_with_default = _make_descriptor(
        [
            {'name': 'primary_llm', 'type': 'llm-model-selector', 'default': 'preset-model'},
            {'name': 'secondary_llm', 'type': 'llm-model-selector'},
        ]
    )
    ap, updates = _make_app(descriptor=descriptor_with_default)
    service = RunnerDefaultConfigService(ap)
    config = {'ai': {'runner': {'id': RUNNER_ID}, 'runner_config': {RUNNER_ID: {}}}}
    pipeline = SimpleNamespace(uuid='pipe-default', config=config)

    assert await service.set_pipeline_llm_model_if_empty('ws-1', pipeline, 'model-new') is False
    assert config['ai']['runner_config'][RUNNER_ID] == {}
    assert updates == []


@pytest.mark.asyncio
async def test_set_pipeline_llm_model_if_empty_returns_false_when_schema_has_no_llm_selector():
    descriptor = _make_descriptor(
        [
            {'name': 'kb', 'type': 'knowledge-base-multi-selector'},
            {'name': 'system_prompt', 'type': 'prompt-editor'},
        ]
    )
    ap, updates = _make_app(descriptor=descriptor)
    service = RunnerDefaultConfigService(ap)
    config = {'ai': {'runner': {'id': RUNNER_ID}}}
    pipeline = SimpleNamespace(uuid='pipe-no-llm', config=config)

    assert await service.set_pipeline_llm_model_if_empty('ws-1', pipeline, 'model-new') is False
    assert updates == []


@pytest.mark.asyncio
async def test_set_pipeline_llm_model_if_empty_propagates_update_pipeline_failure():
    descriptor = _make_descriptor([{'name': 'model', 'type': 'llm-model-selector'}])
    ap, _ = _make_app(descriptor=descriptor)
    ap.pipeline_service.update_pipeline = AsyncMock(side_effect=RuntimeError('db write failed'))
    service = RunnerDefaultConfigService(ap)
    pipeline = SimpleNamespace(uuid='pipe-err', config={'ai': {'runner': {'id': RUNNER_ID}}})

    with pytest.raises(RuntimeError, match='db write failed'):
        await service.set_pipeline_llm_model_if_empty('ws-1', pipeline, 'model-new')


# ---------------------------------------------------------------------------
# auto_set_default_pipeline_llm_model characterization (real SQLite Core query)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize('bad_context', [None, '', '   '])
async def test_auto_set_default_pipeline_rejects_missing_workspace_context(pipeline_db, bad_context):
    ap, updates = _make_app(db_engine=pipeline_db)
    service = RunnerDefaultConfigService(ap)

    with pytest.raises(WorkspaceRequiredError, match='Workspace context is required'):
        await service.auto_set_default_pipeline_llm_model(bad_context, 'model-1')
    assert updates == []


@pytest.mark.asyncio
async def test_auto_set_default_pipeline_respects_workspace_isolation_and_is_default_flag(pipeline_db):
    descriptor = _make_descriptor([{'name': 'model', 'type': 'model-fallback-selector'}])
    ap, updates = _make_app(descriptor=descriptor, db_engine=pipeline_db)
    service = RunnerDefaultConfigService(ap)

    # Seed a default pipeline in another workspace and a non-default pipeline in ws-target.
    await _insert_pipeline(
        pipeline_db,
        uuid='pipe-other-ws',
        workspace_uuid='ws-other',
        is_default=True,
        config={'ai': {'runner': {'id': RUNNER_ID}}},
    )
    await _insert_pipeline(
        pipeline_db,
        uuid='pipe-non-default',
        workspace_uuid='ws-target',
        is_default=False,
        config={'ai': {'runner': {'id': RUNNER_ID}}},
    )

    assert await service.auto_set_default_pipeline_llm_model('ws-target', 'model-1') is False
    assert updates == []

    # Add a real default pipeline in ws-target and verify every supported TenantContext variant works.
    await _insert_pipeline(
        pipeline_db,
        uuid='pipe-target-default',
        workspace_uuid='ws-target',
        is_default=True,
        config={'ai': {'runner': {'id': RUNNER_ID}}},
    )
    ws_ctx = WorkspaceContext(
        workspace_uuid='ws-target',
        membership_uuid='mem-1',
        role='owner',
        permissions=frozenset(),
    )
    req_ctx = RequestContext(
        instance_uuid='inst-1',
        placement_generation=1,
        request_id='req-1',
        auth_type='jwt',
        principal=PrincipalContext(principal_type=PrincipalType.ACCOUNT, account_uuid='acc-1'),
        workspace=ws_ctx,
    )
    exec_ctx = ExecutionContext(instance_uuid='inst-1', workspace_uuid='ws-target', placement_generation=1)
    for ctx in ('ws-target', ws_ctx, req_ctx, exec_ctx):
        updates.clear()
        assert await service.auto_set_default_pipeline_llm_model(ctx, 'model-bound') is True
        assert len(updates) == 1
        recorded_ctx, recorded_uuid, recorded_payload = updates[0]
        assert recorded_ctx == ctx
        assert recorded_uuid == 'pipe-target-default'
        assert recorded_payload == {
            'config': {
                'ai': {
                    'runner': {'id': RUNNER_ID},
                    'runner_config': {RUNNER_ID: {'model': {'primary': 'model-bound', 'fallbacks': []}}},
                }
            }
        }
