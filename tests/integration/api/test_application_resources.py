"""Real resource services and SQLite; only external runtime caches are stubbed."""

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa

from langbot.pkg.api.application import ApplicationAPIException
from langbot.pkg.api.authz import Permission
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.api.http.service.config_revision import ConfigConflict
from langbot.pkg.api.http.service.knowledge import KnowledgeService
from langbot.pkg.api.http.service.model import EmbeddingModelsService, LLMModelsService, RerankModelsService
from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.api.http.service.pipeline import PipelineService
from langbot.pkg.api.http.service.provider import ModelProviderService
from langbot.pkg.entity.persistence.model import EmbeddingModel, LLMModel, ModelProvider, RerankModel
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.rag import KnowledgeBase
from langbot.pkg.rag.knowledge.kbmgr import RAGManager, RuntimeKnowledgeBase
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from tests.integration.api.test_application_foundation import context, foundation  # noqa: F401


@pytest.fixture
async def resources(foundation):  # noqa: F811 - pytest resolves the imported fixture by name.
    api, ap, engine = foundation
    runtime_provider = SimpleNamespace(provider_entity=SimpleNamespace(requester='test-requester'))
    ap.model_mgr = SimpleNamespace(
        is_requester_available=lambda name: True,
        load_provider=AsyncMock(return_value=runtime_provider),
        cache_provider=AsyncMock(),
        reload_provider=AsyncMock(),
        get_provider_by_uuid=AsyncMock(return_value=runtime_provider),
        get_available_requester_manifest_by_name=lambda name: SimpleNamespace(
            spec={'support_type': ['llm', 'text-embedding', 'rerank']}
        ),
        runtime_llm_models_for_workspace=AsyncMock(return_value={}),
    )
    for family in ('llm', 'embedding', 'rerank'):
        setattr(ap.model_mgr, f'load_{family}_model_with_provider', AsyncMock())
        setattr(ap.model_mgr, f'cache_{family}_model', AsyncMock())
        setattr(ap.model_mgr, f'remove_{family}_model', AsyncMock())
    ap.provider_service = ModelProviderService(ap)
    ap.llm_model_service = LLMModelsService(ap)
    ap.embedding_models_service = EmbeddingModelsService(ap)
    ap.rerank_models_service = RerankModelsService(ap)
    ap.pipeline_service = PipelineService(ap)
    ap.bot_service = BotService(ap)
    ap.pipeline_mgr = SimpleNamespace(
        load_pipeline=AsyncMock(),
        remove_pipeline=AsyncMock(),
        prepare_pipeline=AsyncMock(),
        publish_pipeline=Mock(),
    )
    ap.ver_mgr = SimpleNamespace(get_current_version=lambda: 'test-foundation')
    ap.sess_mgr = SimpleNamespace(session_list=[])
    ap.plugin_connector = SimpleNamespace(is_enable_plugin=False)
    ap.rag_mgr = RAGManager(ap)
    ap.knowledge_service = KnowledgeService(ap)
    return api, ap, engine


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('family', 'table'), [('llm', LLMModel), ('embedding', EmbeddingModel), ('rerank', RerankModel)]
)
async def test_provider_models_sql_ownership_and_secret_round_trip(resources, family, table):
    api, _, engine = resources
    provider = await api.execute(
        'provider.create',
        context(),
        {
            'provider_data': {
                'name': 'provider',
                'requester': 'test-requester',
                'base_url': 'https://example.test/v1',
                'api_keys': ['secret-key'],
                'workspace_uuid': 'workspace-b',
            }
        },
    )
    model = await api.execute(
        f'model.{family}.create',
        context(),
        {
            'model_data': {
                'name': 'model',
                'provider_uuid': provider,
                'extra_args': {'api_key': 'model-secret'},
                'workspace_uuid': 'workspace-b',
            }
        },
    )
    reader = context(permissions={Permission.RESOURCE_VIEW})
    visible = await api.execute(f'model.{family}.get', reader, {'model_uuid': model})
    assert visible['extra_args']['api_key'] == '***'
    assert visible['provider']['api_keys'] == ['***']
    with pytest.raises(ApplicationAPIException) as denied:
        await api.execute(f'model.{family}.get', reader, {'model_uuid': model, 'include_secret': True})
    assert denied.value.error.code == 'permission_denied'
    manager = context(permissions={Permission.RESOURCE_VIEW, Permission.RESOURCE_MANAGE})
    with pytest.raises(ApplicationAPIException) as denied:
        await api.execute(f'model.{family}.get', manager, {'model_uuid': model, 'include_secret': True})
    assert denied.value.error.code == 'permission_denied'
    for operation, payload in (
        (f'model.{family}.get', {'model_uuid': model}),
        (f'model.{family}.update', {'model_uuid': model, 'model_data': {'name': 'stolen'}}),
        (f'model.{family}.create', {'model_data': {'name': 'foreign-provider', 'provider_uuid': provider}}),
        ('provider.update', {'provider_uuid': provider, 'provider_data': {'name': 'stolen'}}),
    ):
        with pytest.raises(ApplicationAPIException) as missing:
            await api.execute(operation, context('workspace-b'), payload)
        assert missing.value.error.code == 'resource_not_found'
    await api.execute(
        'provider.update',
        context(),
        {'provider_uuid': provider, 'provider_data': {'name': 'renamed', 'api_keys': ['***']}},
    )
    await api.execute(
        f'model.{family}.update',
        context(),
        {'model_uuid': model, 'model_data': {'name': 'renamed-model', 'extra_args': {'api_key': '***'}}},
    )
    async with engine.connect() as connection:
        stored_provider = (
            (await connection.execute(sa.select(ModelProvider).where(ModelProvider.uuid == provider))).mappings().one()
        )
        stored_model = (await connection.execute(sa.select(table).where(table.uuid == model))).mappings().one()
        assert stored_provider['workspace_uuid'] == stored_model['workspace_uuid'] == 'workspace-a'
        assert stored_provider['api_keys'] == ['secret-key']
        assert stored_provider['name'] == 'renamed'
        assert stored_model['extra_args']['api_key'] == 'model-secret'
        assert stored_model['name'] == 'renamed-model'
        assert (await connection.execute(sa.select(sa.func.count()).select_from(table))).scalar_one() == 1
    await api.execute(f'model.{family}.delete', context(), {'model_uuid': model})
    assert await api.execute(f'model.{family}.list', context(), {}) == []


@pytest.mark.asyncio
async def test_optional_model_defaults_and_missing_resource_have_distinct_results(resources):
    api, ap, _ = resources
    ap.instance_config.data['space'] = {'disable_models_service': True}
    assert await api.execute('model.llm.starred.get', context(), {}) is None
    assert await api.execute('model.llm.default.get', context(), {}) is None
    with pytest.raises(ApplicationAPIException) as missing:
        await api.execute('model.llm.get', context(), {'model_uuid': 'missing'})
    assert missing.value.error.status_code == 404


@pytest.mark.asyncio
async def test_pipeline_operations_report_ignored_legacy_keys(resources):
    api, _, _ = resources
    config = {'trigger': {}, 'safety': {}}
    created = await api.execute('pipeline.create', context(), {'pipeline_data': {'name': 'legacy', 'config': config}})
    ident = created['uuid']
    assert created['ignored_keys'] == ['safety', 'trigger']
    updated = await api.execute(
        'pipeline.update', context(), {'pipeline_uuid': ident, 'pipeline_data': {'config': config}}
    )
    assert updated == {'ignored_keys': ['safety', 'trigger']}
    stored = await api.execute('pipeline.get', context(), {'pipeline_uuid': ident})
    assert not config.keys() & stored['config'].keys()


@pytest.mark.asyncio
async def test_pipeline_copy_update_and_isolation_use_real_persistence(resources):
    api, _, engine = resources
    config = {'ai': {'api_key': 'pipeline-secret'}}
    pipeline = await api.execute(
        'pipeline.create', context(), {'pipeline_data': {'name': 'pipeline', 'config': config}}
    )
    copied = await api.execute('pipeline.copy', context(), {'pipeline_uuid': pipeline})
    assert copied != pipeline
    await api.execute(
        'pipeline.update',
        context(),
        {
            'pipeline_uuid': pipeline,
            'pipeline_data': {
                'name': 'updated',
                'workspace_uuid': 'workspace-b',
                'config': {'ai': {'api_key': '***'}},
            },
        },
    )
    viewer = context(permissions={Permission.RESOURCE_VIEW})
    assert (await api.execute('pipeline.get', viewer, {'pipeline_uuid': pipeline}))['config']['ai']['api_key'] == '***'
    with pytest.raises(ApplicationAPIException):
        await api.execute('pipeline.copy', context('workspace-b'), {'pipeline_uuid': pipeline})
    with pytest.raises(ApplicationAPIException):
        await api.execute('pipeline.delete', context('workspace-b'), {'pipeline_uuid': pipeline})
    async with engine.connect() as connection:
        rows = (await connection.execute(sa.select(LegacyPipeline))).mappings().all()
        assert len(rows) == 2
        assert {row['workspace_uuid'] for row in rows} == {'workspace-a'}
        assert {row['config']['ai']['api_key'] for row in rows} == {'pipeline-secret'}
        assert {row['name'] for row in rows} == {'updated', 'pipeline (Copy)'}
    await api.execute('pipeline.delete', context(), {'pipeline_uuid': copied})
    assert len(await api.execute('pipeline.list', context(), {})) == 1


@pytest.mark.asyncio
async def test_knowledge_draft_crud_and_secret_projection_with_real_rag_manager(resources):
    api, _, engine = resources
    kb = await api.execute(
        'knowledge.base.create',
        context(),
        {
            'kb_data': {
                'name': 'draft',
                'knowledge_engine_plugin_id': 'test/engine',
                'defer_initialization': True,
                'creation_settings': {'api_key': 'knowledge-secret'},
                'retain_originals': True,
                'workspace_uuid': 'workspace-b',
            }
        },
    )
    visible = await api.execute('knowledge.base.get', context(permissions={Permission.RESOURCE_VIEW}), {'kb_uuid': kb})
    assert visible['creation_settings']['api_key'] == '***'
    assert visible['retain_originals'] is True
    assert visible['initialized'] is False
    await api.execute(
        'knowledge.base.update',
        context(),
        {'kb_uuid': kb, 'kb_data': {'name': 'updated', 'workspace_uuid': 'workspace-b'}},
    )
    for operation, payload in (
        ('knowledge.base.get', {'kb_uuid': kb}),
        ('knowledge.base.update', {'kb_uuid': kb, 'kb_data': {'name': 'stolen'}}),
        ('knowledge.base.delete', {'kb_uuid': kb}),
    ):
        with pytest.raises(ApplicationAPIException) as missing:
            await api.execute(operation, context('workspace-b'), payload)
        assert missing.value.error.code == 'resource_not_found'
    async with engine.connect() as connection:
        row = (await connection.execute(sa.select(KnowledgeBase).where(KnowledgeBase.uuid == kb))).mappings().one()
        assert row['workspace_uuid'] == 'workspace-a'
        assert row['name'] == 'updated'
        assert row['retain_originals'] is True
        assert row['creation_settings']['api_key'] == 'knowledge-secret'
    await api.execute('knowledge.base.delete', context(), {'kb_uuid': kb})
    async with engine.connect() as connection:
        assert (await connection.execute(sa.select(sa.func.count()).select_from(KnowledgeBase))).scalar_one() == 0


@pytest.mark.asyncio
async def test_knowledge_form_persists_metadata_during_create_initialize_and_update(resources, monkeypatch):
    api, _, engine = resources
    plugin_create = AsyncMock(side_effect=RuntimeError('initialization failed'))
    monkeypatch.setattr(RuntimeKnowledgeBase, '_on_kb_create', plugin_create)
    kb = await api.execute(
        'knowledge.base.create',
        context(),
        {
            'kb_data': {
                'name': 'draft',
                'emoji': '📋',
                'knowledge_engine_plugin_id': 'test/engine',
                'defer_initialization': True,
            }
        },
    )

    async def stored():
        async with engine.connect() as connection:
            row = (await connection.execute(sa.select(KnowledgeBase).where(KnowledgeBase.uuid == kb))).mappings().one()
            return (
                row['initialized'],
                row['name'],
                row['description'],
                row['emoji'],
                row['retrieval_settings'],
                row['retain_originals'],
            )

    assert await stored() == (False, 'draft', '', '📋', {}, False)
    payload = {
        'kb_uuid': kb,
        'kb_data': {
            'initialize_engine': True,
            'emoji': '🚀',
            'name': 'ready',
            'description': 'first',
            'retrieval_settings': {'top_k': 3},
            'retain_originals': True,
        },
    }
    with pytest.raises(ApplicationAPIException):
        await api.execute('knowledge.base.update', context(), payload)
    assert await stored() == (False, 'draft', '', '📋', {}, False)
    plugin_create.side_effect = None
    await api.execute('knowledge.base.update', context(), payload)
    assert await stored() == (True, 'ready', 'first', '🚀', {'top_k': 3}, True)

    await api.execute(
        'knowledge.base.update', context(), {'kb_uuid': kb, 'kb_data': {'emoji': '🎨', 'description': 'second'}}
    )
    assert await stored() == (True, 'ready', 'second', '🎨', {'top_k': 3}, True)
    with pytest.raises(ApplicationAPIException):
        await api.execute('knowledge.base.update', context(), {'kb_uuid': kb, 'kb_data': {'retain_originals': 'false'}})
    assert (await stored())[-1] is True
    await api.execute('knowledge.base.update', context(), {'kb_uuid': kb, 'kb_data': {'retain_originals': False}})
    assert await stored() == (True, 'ready', 'second', '🎨', {'top_k': 3}, False)


async def _knowledge_draft(api):
    return await api.execute(
        'knowledge.base.create',
        context(),
        {'kb_data': {'name': 'Draft', 'knowledge_engine_plugin_id': 'test/engine', 'defer_initialization': True}},
    )


@pytest.mark.asyncio
async def test_failed_initialization_preserves_a_newer_save_and_retries_the_engine(resources, monkeypatch):
    api, ap, _ = resources
    kb = await _knowledge_draft(api)
    service = ap.knowledge_service
    request = context()
    original = await service.get_knowledge_base(request, kb)
    edit = {
        'name': 'Revised',
        'description': 'From another tab',
        'retain_originals': True,
        'retrieval_settings': {'top_k': 5},
    }
    saved = None

    async def fail_after_save(_context):
        nonlocal saved
        current = await service.get_knowledge_base(request, kb)
        saved = await service.update_knowledge_base(request, kb, edit, expected_revision=current['config_revision'])
        raise RuntimeError('plugin unavailable')

    create = AsyncMock(side_effect=fail_after_save)
    monkeypatch.setattr(RuntimeKnowledgeBase, '_on_kb_create', create)
    with pytest.raises(RuntimeError, match='plugin unavailable'):
        await service.update_knowledge_base(
            request,
            kb,
            {'initialize_engine': True, 'name': 'First attempt'},
            expected_revision=original['config_revision'],
        )
    assert saved is not None
    draft = await service.get_knowledge_base(request, kb)
    assert {key: draft[key] for key in edit} == edit
    assert draft['initialized'] is False
    assert draft['config_revision'] not in (saved, original['config_revision'])
    assert await ap.rag_mgr.get_knowledge_base_by_uuid(request, kb) is None
    with pytest.raises(ConfigConflict):
        await service.update_knowledge_base(request, kb, {'name': 'Stale'}, expected_revision=saved)

    create.side_effect = None
    await service.update_knowledge_base(
        request, kb, {**edit, 'initialize_engine': True}, expected_revision=draft['config_revision']
    )
    assert create.await_count == 2
    assert (await service.get_knowledge_base(request, kb))['initialized'] is True
    assert await ap.rag_mgr.get_knowledge_base_by_uuid(request, kb) is not None


@pytest.mark.asyncio
async def test_late_cache_refresh_cannot_republish_a_failed_draft(resources, monkeypatch):
    api, ap, _ = resources
    kb = await _knowledge_draft(api)
    service = ap.knowledge_service
    loading, resume = asyncio.Event(), asyncio.Event()
    load = ap.rag_mgr.load_knowledge_base

    async def delayed_load(ctx, row):
        if row['name'] == 'Late save':
            loading.set()
            await resume.wait()
        return await load(ctx, row)

    editor = None

    async def fail_while_editor_is_loading(_context):
        nonlocal editor
        editor = asyncio.create_task(service.update_knowledge_base(context(), kb, {'name': 'Late save'}))
        await asyncio.wait_for(loading.wait(), timeout=10)
        resume.set()
        raise RuntimeError('engine failed')

    monkeypatch.setattr(ap.rag_mgr, 'load_knowledge_base', delayed_load)
    monkeypatch.setattr(RuntimeKnowledgeBase, '_on_kb_create', AsyncMock(side_effect=fail_while_editor_is_loading))
    try:
        with pytest.raises(RuntimeError, match='engine failed'):
            await service.update_knowledge_base(context(), kb, {'initialize_engine': True})
    finally:
        resume.set()
        if editor is not None:
            await editor

    draft = await service.get_knowledge_base(context(), kb)
    assert draft['initialized'] is False and draft['name'] == 'Late save'
    assert await ap.rag_mgr.get_knowledge_base_by_uuid(context(), kb) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [RuntimeError, asyncio.CancelledError])
async def test_draft_survives_runtime_load_and_cleanup_failure(resources, monkeypatch, failure):
    api, ap, _ = resources
    kb = await _knowledge_draft(api)
    service = ap.knowledge_service
    with monkeypatch.context() as patch:
        patch.setattr(ap.rag_mgr, 'load_knowledge_base', AsyncMock(side_effect=failure('load failed')))
        patch.setattr(
            ap.rag_mgr,
            'remove_knowledge_base_from_runtime',
            AsyncMock(side_effect=[None, RuntimeError('cleanup failed')]),
        )
        with pytest.raises(failure, match='load failed'):
            await service.update_knowledge_base(context(), kb, {'initialize_engine': True, 'name': 'Not ready'})
    draft = await service.get_knowledge_base(context(), kb)
    assert draft['initialized'] is False and draft['name'] == 'Draft'


@pytest.mark.asyncio
async def test_legacy_initializer_cannot_replace_a_winner_during_validation(resources, monkeypatch):
    api, ap, _ = resources
    kb = await _knowledge_draft(api)
    service = ap.knowledge_service
    create = AsyncMock()
    monkeypatch.setattr(RuntimeKnowledgeBase, '_on_kb_create', create)
    validate = service._validate_schema_required_fields

    async def finish_other_request(*args):
        monkeypatch.setattr(service, '_validate_schema_required_fields', validate)
        await service.update_knowledge_base(context(), kb, {'initialize_engine': True, 'name': 'Winner'})

    monkeypatch.setattr(service, '_validate_schema_required_fields', finish_other_request)
    with pytest.raises(ConfigConflict):
        await service.update_knowledge_base(context(), kb, {'initialize_engine': True, 'name': 'Late'})
    create.assert_awaited_once()
    current = await service.get_knowledge_base(context(), kb)
    assert current['initialized'] is True and current['name'] == 'Winner'
    assert await ap.rag_mgr.get_knowledge_base_by_uuid(context(), kb) is not None


def _legacy_parser(workspace='workspace-a', **overrides):
    return sa.insert(PluginSetting).values(
        workspace_uuid=workspace,
        plugin_author='langbot-team',
        plugin_name='GeneralParsers',
        config={'enable_vision': 'yes', 'vision_llm_model_uuid': ' vision-a ', 'private_setting': 'never-copy'},
        **overrides,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('installation', 'inherit'),
    [
        (None, False),
        ({}, True),
        ({'permission_grants': {'capabilities': ['models.invoke']}}, True),
        ({'enabled': False}, False),
        ({'tombstoned_at': datetime(2026, 1, 1)}, False),
        ({'permission_grants': {'capabilities': ['models.read']}}, False),
    ],
)
async def test_legacy_vision_inherits_only_active_workspace_settings(resources, installation, inherit):
    api, ap, engine = resources
    settings = {'chunk_size': 321}
    async with engine.begin() as connection:
        await connection.execute(_legacy_parser('workspace-b'))
        if installation is not None:
            await connection.execute(_legacy_parser(**installation))
        for plugin_id in (LANGRAG_PLUGIN_ID, 'other/engine'):
            await connection.execute(
                sa.insert(KnowledgeBase).values(
                    uuid=plugin_id,
                    name='Old',
                    workspace_uuid='workspace-a',
                    knowledge_engine_plugin_id=plugin_id,
                    creation_settings=settings,
                )
            )
    await ap.rag_mgr.load_knowledge_bases_from_db()
    ap.plugin_connector.require_workspace_context = AsyncMock()
    ap.plugin_connector.call_rag_ingest = AsyncMock()
    listed = {item['uuid']: item for item in await api.execute('knowledge.base.list', context(), {})}
    execution = ExecutionContext.from_request(context())
    for plugin_id in (LANGRAG_PLUGIN_ID, 'other/engine'):
        expected = dict(settings)
        if inherit and plugin_id == LANGRAG_PLUGIN_ID:
            expected.update(enable_vision=True, vision_llm_model_uuid='vision-a')
        detail = await api.execute('knowledge.base.get', context(), {'kb_uuid': plugin_id})
        assert listed[plugin_id]['creation_settings'] == detail['creation_settings'] == expected
        runtime = await ap.rag_mgr.get_knowledge_base_by_uuid(execution, plugin_id)
        await runtime._ingest_document(execution, {'document_id': 'doc'}, 'artifact:doc')
        invoked, payload = ap.plugin_connector.call_rag_ingest.await_args.args
        assert invoked == plugin_id and payload['creation_settings'] == expected
    async with engine.connect() as connection:
        assert (await connection.execute(sa.select(KnowledgeBase.creation_settings))).scalars().all() == [
            settings,
            settings,
        ]


@pytest.mark.asyncio
async def test_legacy_vision_rechecks_grant_after_kb_rename(resources):
    api, ap, engine = resources
    async with engine.begin() as connection:
        await connection.execute(_legacy_parser())
        await connection.execute(
            sa.insert(KnowledgeBase).values(
                uuid='legacy',
                name='Old',
                workspace_uuid='workspace-a',
                knowledge_engine_plugin_id=LANGRAG_PLUGIN_ID,
                retrieval_mode='vector',
                creation_settings={'embedding_model_uuid': 'original'},
            )
        )
    ap.plugin_connector.require_workspace_context = AsyncMock()
    ap.plugin_connector.call_rag_ingest = AsyncMock()
    await api.execute('knowledge.base.update', context(), {'kb_uuid': 'legacy', 'kb_data': {'name': 'Renamed'}})
    async with engine.begin() as connection:
        await connection.execute(sa.update(PluginSetting).values(permission_grants={'capabilities': []}))
    execution = ExecutionContext.from_request(context())
    detail = await api.execute('knowledge.base.get', context(), {'kb_uuid': 'legacy'})
    assert detail['creation_settings'] == {'embedding_model_uuid': 'original'}
    runtime = await ap.rag_mgr.get_knowledge_base_by_uuid(execution, 'legacy')
    await runtime._ingest_document(execution, {'document_id': 'doc'}, 'artifact:doc')
    assert ap.plugin_connector.call_rag_ingest.await_args.args[1]['creation_settings'] == detail['creation_settings']


@pytest.mark.asyncio
async def test_langrag_new_defaults_and_explicit_override_preserve_index_settings(resources, monkeypatch):
    api, ap, engine = resources
    async with engine.begin() as connection:
        await connection.execute(_legacy_parser())
        await connection.execute(
            sa.insert(KnowledgeBase).values(
                uuid='old',
                name='Old',
                workspace_uuid='workspace-a',
                knowledge_engine_plugin_id=LANGRAG_PLUGIN_ID,
                creation_settings={'chunk_size': 321, 'embedding_model_uuid': 'original'},
                retrieval_mode='vector',
            )
        )
    ap.plugin_connector = SimpleNamespace(
        is_enable_plugin=True,
        require_workspace_context=AsyncMock(),
        list_knowledge_engines=AsyncMock(return_value=[{'plugin_id': LANGRAG_PLUGIN_ID}]),
        get_rag_creation_schema=AsyncMock(return_value=[{'name': 'embedding_model_uuid', 'required': False}]),
        get_rag_retrieval_schema=AsyncMock(return_value=[]),
        call_rag_ingest=AsyncMock(),
    )
    monkeypatch.setattr(RuntimeKnowledgeBase, '_on_kb_create', AsyncMock())
    new = await api.execute(
        'knowledge.base.create', context(), {'kb_data': {'knowledge_engine_plugin_id': LANGRAG_PLUGIN_ID}}
    )
    assert (await api.execute('knowledge.base.get', context(), {'kb_uuid': new}))['creation_settings'] == {
        'enable_vision': False
    }
    for invalid in ({'enable_vision': 'false'}, {'enable_vision': True, 'vision_llm_model_uuid': ' '}):
        with pytest.raises(ApplicationAPIException):
            await api.execute(
                'knowledge.base.update', context(), {'kb_uuid': 'old', 'kb_data': {'creation_settings': invalid}}
            )
    for enabled, model in [(False, ''), (True, 'override')]:
        vision = {'enable_vision': enabled, 'vision_llm_model_uuid': model}
        submitted = {**vision, 'chunk_size': 99, 'embedding_model_uuid': 'changed', 'other': True}
        await api.execute(
            'knowledge.base.update', context(), {'kb_uuid': 'old', 'kb_data': {'creation_settings': submitted}}
        )
        expected = {'chunk_size': 321, 'embedding_model_uuid': 'original', **vision}
        async with engine.connect() as connection:
            stored = await connection.scalar(
                sa.select(KnowledgeBase.creation_settings).where(KnowledgeBase.uuid == 'old')
            )
        assert stored == expected
        execution = ExecutionContext.from_request(context())
        runtime = await ap.rag_mgr.get_knowledge_base_by_uuid(execution, 'old')
        await runtime._ingest_document(execution, {'document_id': 'doc'}, 'artifact:doc')
        assert ap.plugin_connector.call_rag_ingest.await_args.args[1]['creation_settings'] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(('operation', 'field'), [('store', 'file_id'), ('store_artifact', 'artifact_id')])
async def test_knowledge_upload_ignores_only_legacy_parser_input(resources, monkeypatch, operation, field):
    api, ap, _ = resources
    service = AsyncMock(return_value=42)
    monkeypatch.setattr(ap.knowledge_service, 'store_file' if operation == 'store' else operation, service)
    op = 'knowledge.file.' + operation
    assert 'parser_plugin_id' not in api._operations[op].input_type.model_json_schema()['properties']
    payload = {'kb_uuid': 'kb', field: 'doc', 'parser_plugin_id': 'langbot-team/GeneralParsers'}
    assert await api.execute(op, context(), payload) == 42
    assert service.await_args.kwargs == {'kb_uuid': 'kb', field: 'doc', 'convert_to_markdown': True}
    assert await api.execute(op, context(), {**payload, 'convert_to_markdown': False}) == 42
    assert service.await_args.kwargs == {'kb_uuid': 'kb', field: 'doc', 'convert_to_markdown': False}
    with pytest.raises(ApplicationAPIException) as error:
        await api.execute(op, context(), {**payload, 'unknown_upload_option': True})
    assert error.value.error.code == 'invalid_input'
    assert service.await_count == 2


@pytest.mark.asyncio
async def test_chat_management_uses_scoped_history_and_real_connection_queues(resources, monkeypatch):
    from langbot.pkg.api.application import ApplicationAPI
    from langbot.pkg.api.application.connection_operations import operations
    from langbot.pkg.platform.sources import websocket_manager
    from langbot.pkg.platform.adapters.websocket.adapter import WebSocketAdapter
    from langbot.pkg.platform.sources.websocket_adapter import WebSocketMessage, WebSocketSession

    api, ap, _ = resources
    pipeline = await api.execute(
        'pipeline.create', context(), {'pipeline_data': {'name': 'chat', 'config': {'ai': {}}}}
    )
    api = ApplicationAPI(ap, operations=operations())
    manager = websocket_manager.WebSocketConnectionManager()
    monkeypatch.setattr(websocket_manager, 'ws_connection_manager', manager)
    owned = await manager.add_connection(
        None, websocket_manager.WebSocketScope.from_context(context()), pipeline, 'person'
    )
    foreign = await manager.add_connection(
        None, websocket_manager.WebSocketScope.from_context(context('workspace-b')), pipeline, 'person'
    )
    stale = await manager.add_connection(
        None, websocket_manager.WebSocketScope('foundation-instance', 'workspace-a', 2), pipeline, 'person'
    )
    visible = await api.execute('pipeline.chat.connections', context(), {'pipeline_uuid': pipeline})
    assert [row['connection_id'] for row in visible['connections']] == [owned.connection_id]
    await api.execute('pipeline.chat.broadcast', context(), {'pipeline_uuid': pipeline, 'message': '你好'})
    assert owned.send_queue.get_nowait()['message'] == '你好'
    assert foreign.send_queue.empty()
    assert stale.send_queue.empty()
    with pytest.raises(ApplicationAPIException):
        await api.execute(
            'pipeline.chat.broadcast', context('workspace-b'), {'pipeline_uuid': pipeline, 'message': 'stolen'}
        )
    assert owned.send_queue.empty()

    adapter = WebSocketAdapter.model_construct(
        ap=ap,
        websocket_person_session=WebSocketSession(id='person'),
        websocket_group_session=WebSocketSession(id='group'),
    )
    message = WebSocketMessage(id=1, role='user', content='history', message_chain=[], timestamp='2026-10-24')
    adapter.websocket_person_session.append_message(pipeline, message)
    adapter.websocket_group_session.append_message(pipeline, message)
    ap.platform_mgr = SimpleNamespace(get_websocket_proxy_bot=AsyncMock(return_value=SimpleNamespace(adapter=adapter)))
    assert (
        await api.execute('pipeline.chat.history', context(), {'pipeline_uuid': pipeline, 'session_type': 'person'})
    )[0]['content'] == 'history'
    await api.execute('pipeline.chat.reset', context(), {'pipeline_uuid': pipeline, 'session_type': 'person'})
    assert (
        await api.execute('pipeline.chat.history', context(), {'pipeline_uuid': pipeline, 'session_type': 'person'})
        == []
    )
    assert len(adapter.websocket_group_session.message_lists[pipeline]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('extension', ['txt', 'zip'])
async def test_knowledge_upload_returns_real_integer_task_id(resources, tmp_path, monkeypatch, extension):
    import asyncio
    import io
    import zipfile

    from langbot.pkg.core.taskmgr import AsyncTaskManager
    from langbot.pkg.entity.persistence.rag import File
    from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState
    from langbot.pkg.storage.artifacts import ArtifactService
    from langbot.pkg.storage.mgr import StorageMgr
    from langbot.pkg.storage.providers import localstorage

    api, ap, engine = resources
    workspace = '00000000-0000-0000-0000-00000000000a'
    request = context(workspace)
    execution = ExecutionContext.from_request(request)
    kb_data = {
        'uuid': 'ingestion-kb',
        'workspace_uuid': workspace,
        'name': 'Ingestion',
        'knowledge_engine_plugin_id': 'test/engine',
        'collection_id': 'ingestion-kb',
        'creation_settings': {},
        'retrieval_settings': {},
        'initialized': True,
    }
    async with engine.begin() as connection:
        await connection.execute(
            sa.insert(Workspace).values(
                uuid=workspace,
                instance_uuid=request.instance_uuid,
                name='Ingestion',
                slug='ingestion',
                source='cloud_projection',
            )
        )
        await connection.execute(
            sa.insert(WorkspaceExecutionState).values(
                workspace_uuid=workspace, instance_uuid=request.instance_uuid, active_generation=1, source='cloud'
            )
        )
        await connection.execute(sa.insert(KnowledgeBase).values(**kb_data))
    ap.event_loop = asyncio.get_running_loop()
    ap.task_mgr = AsyncTaskManager(ap)
    monkeypatch.setattr(localstorage, 'LOCAL_STORAGE_PATH', str(tmp_path / 'uploads'))
    ap.storage_mgr = StorageMgr(ap)
    ap.artifact_service = ArtifactService(ap)
    ap.storage_mgr.storage_provider = localstorage.LocalStorageProvider(ap)
    entered, release = asyncio.Event(), asyncio.Event()

    async def ingest(_plugin_id, _payload):
        entered.set()
        await release.wait()
        return {'document_id': 'engine-document', 'status': 'completed'}

    ap.plugin_connector = SimpleNamespace(
        is_enable_plugin=True,
        require_workspace_context=AsyncMock(side_effect=lambda scope: scope),
        list_knowledge_engines=AsyncMock(
            return_value=[{'plugin_id': 'test/engine', 'capabilities': ['doc_ingestion']}]
        ),
        call_rag_ingest=AsyncMock(side_effect=ingest),
    )
    await ap.rag_mgr.load_knowledge_base(execution, KnowledgeBase(**kb_data))
    content = b'A document for ingestion.'
    if extension == 'zip':
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as archive:
            archive.writestr('document.txt', content)
        content = buffer.getvalue()
    upload = (
        await api.execute('file.document.upload', request, {'filename': 'document.' + extension, 'content': content})
    )['file_id']
    try:
        payload = {'kb_uuid': kb_data['uuid'], 'file_id': upload}
        if extension == 'txt':
            payload['parser_plugin_id'] = 'langbot-team/GeneralParsers'
        task_id = await api.execute('knowledge.file.store', request, payload)
        assert type(task_id) is int
        task = ap.task_mgr.get_task_by_id(
            task_id, instance_uuid=request.instance_uuid, workspace_uuid=workspace, placement_generation=1
        )
        assert task is not None and task.kind == 'knowledge-operation'
        await asyncio.wait_for(entered.wait(), 5)
        async with engine.connect() as connection:
            pending = (
                (await connection.execute(sa.select(File).where(File.workspace_uuid == workspace))).mappings().one()
            )
        assert pending['kb_id'] == kb_data['uuid'] and pending['status'] == 'processing'
        release.set()
        await asyncio.wait_for(task.task, 5)
        async with engine.connect() as connection:
            stored = (await connection.execute(sa.select(File).where(File.uuid == pending['uuid']))).mappings().one()
        assert stored['status'] == 'completed' and stored['engine_document_id'] == 'engine-document'
        assert not await ap.storage_mgr.exists_scoped_object_key(
            execution, upload, expected_owner_type='upload_document'
        )
    finally:
        release.set()
        tasks = [wrapper.task for wrapper in ap.task_mgr.get_all_tasks()]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['reject', 'cancel'])
@pytest.mark.parametrize('edited', [False, True])
async def test_interrupted_creation_keeps_only_a_newer_edit_as_a_retryable_draft(resources, outcome, edited):
    api, ap, _ = resources
    ctx = context()
    starting, release = asyncio.Event(), asyncio.Event()
    attempts = []

    async def initialize(plugin_id, kb_uuid, config):
        attempts.append(kb_uuid)
        if len(attempts) == 1:
            starting.set()
            await release.wait()
            raise RuntimeError('engine unavailable')

    async def bind(context):
        return context

    ap.plugin_connector.require_workspace_context = bind
    ap.plugin_connector.rag_on_kb_create = initialize
    data = {'kb_data': {'name': 'Library', 'knowledge_engine_plugin_id': 'test/engine'}}
    creation = asyncio.create_task(api.execute('knowledge.base.create', ctx, data))
    try:
        await asyncio.wait_for(starting.wait(), 5)
        if edited:
            service = ap.knowledge_service
            visible = await service.get_knowledge_base(ctx, attempts[0])
            saved = await service.update_knowledge_base(
                ctx, attempts[0], {'name': 'Newer'}, expected_revision=visible['config_revision']
            )
        if outcome == 'cancel':
            creation.cancel()
        else:
            release.set()
        with pytest.raises(asyncio.CancelledError if outcome == 'cancel' else ApplicationAPIException):
            await creation
    finally:
        if not creation.done():
            creation.cancel()
        await asyncio.gather(creation, return_exceptions=True)

    key = attempts[0]
    if edited:
        draft = await service.get_knowledge_base(ctx, key)
        assert draft is not None and draft['name'] == 'Newer'
        assert not draft['initialized'] and draft['config_revision'] != saved
        assert await ap.rag_mgr.get_knowledge_base_by_uuid(ctx, key) is None
        await service.update_knowledge_base(
            ctx, key, {'initialize_engine': True}, expected_revision=draft['config_revision']
        )
        assert attempts == [key, key]
        ready = await service.get_knowledge_base(ctx, key)
        assert ready['initialized'] and ready['name'] == 'Newer'
    else:
        assert await ap.knowledge_service.get_knowledge_bases(ctx) == []
        assert await ap.rag_mgr.get_knowledge_base_by_uuid(ctx, key) is None
        retry = await api.execute('knowledge.base.create', ctx, data)
        assert retry != key and attempts == [key, retry]
        assert [kb['uuid'] for kb in await ap.knowledge_service.get_knowledge_bases(ctx)] == [retry]


@pytest.mark.asyncio
async def test_runtime_load_failure_does_not_consume_the_knowledge_quota(resources, monkeypatch):
    _, ap, _ = resources
    ap.instance_config.data['system'] = {'limitation': {'max_knowledge_bases': 1}}
    context_a = context()
    data = {'name': 'Library', 'knowledge_engine_plugin_id': 'test/engine'}

    async def unavailable(self):
        raise RuntimeError('runtime unavailable')

    with monkeypatch.context() as patch:
        patch.setattr(RuntimeKnowledgeBase, 'initialize', unavailable)
        with pytest.raises(RuntimeError, match='runtime unavailable'):
            await ap.knowledge_service.create_knowledge_base(context_a, data)
    assert await ap.knowledge_service.get_knowledge_bases(context_a) == []
    draft = await ap.knowledge_service.create_knowledge_base(context_a, {**data, 'defer_initialization': True})
    assert (await ap.knowledge_service.get_knowledge_base(context_a, draft))['initialized'] is False
