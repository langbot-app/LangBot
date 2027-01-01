"""Unit tests for processor workspace operations authorization and catalog (LANG-226)."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.api.application.api import ApplicationAPI
from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.application.tool_grants import (
    get_workspace_operations_catalog,
    validate_grant_change,
    validate_operation_preferences,
)
from langbot.pkg.api.authz import Permission, permissions_for_role
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.service.agent import AgentService
from langbot.pkg.api.http.service.pipeline import PipelineService
from langbot.pkg.pipeline.extension_preferences import normalize_extension_preferences


def make_context(role: str, permissions: frozenset[str] | None = None) -> RequestContext:
    if permissions is None:
        permissions = permissions_for_role(role)
    return RequestContext(
        instance_uuid='test-instance',
        placement_generation=1,
        request_id='req-1',
        auth_type='cookie',
        principal=PrincipalContext(
            principal_type=PrincipalType.ACCOUNT,
            account_uuid='acc-1',
        ),
        workspace=WorkspaceContext(
            workspace_uuid='ws-1',
            membership_uuid='mem-1',
            role=role,
            permissions=permissions,
        ),
    )


@pytest.fixture
def test_host(monkeypatch):
    monkeypatch.setattr('langbot.pkg.api.application.api.get_workspace_language', AsyncMock(return_value='en_US'))
    host = SimpleNamespace(
        logger=Mock(),
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(
                return_value=SimpleNamespace(instance_uuid='test-instance', placement_generation=1)
            )
        ),
        # This fixture uses legacy policy-based nodes without a personal pairing.
        persistence_mgr=SimpleNamespace(
            tenant_uow=lambda _: nullcontext(
                SimpleNamespace(session=SimpleNamespace(scalar=AsyncMock(return_value=None)))
            )
        ),
    )
    host.application_api = ApplicationAPI(host)
    return host


# 1. Admin 可以勾选 provider_secret.manage 级别的操作，member 不能
def test_admin_can_grant_provider_secret_manage_and_member_cannot(test_host):
    admin_ctx = make_context('admin')
    # model.llm.create requires provider_secret.manage and has exposure == 'all'
    granted = validate_grant_change(test_host, admin_ctx, [], ['model.llm.create'])
    assert granted == ['model.llm.create']

    member_ctx = make_context('viewer')
    with pytest.raises(ApplicationAPIException) as exc_info:
        validate_grant_change(test_host, member_ctx, [], ['model.llm.create'])
    assert exc_info.value.error.code == 'permission_denied'
    assert exc_info.value.error.status_code == 403
    assert 'model.llm.create' in exc_info.value.error.details['operations']


# 2. Member 修改一个已经包含高权限勾选项的流水线的其他字段时，可以保存
def test_member_can_save_pipeline_with_existing_high_privilege_grants(test_host):
    # Member only has RESOURCE_VIEW and RESOURCE_MANAGE, NOT provider_secret.manage
    member_ctx = make_context(
        'operator',
        frozenset({Permission.RESOURCE_VIEW.value, Permission.RESOURCE_MANAGE.value}),
    )

    old_ids = ['model.llm.create', 'bot.list']
    # Same operations kept, no new operations added
    new_ids = ['bot.list', 'model.llm.create']

    result = validate_grant_change(test_host, member_ctx, old_ids, new_ids)
    assert result == ['bot.list', 'model.llm.create']

    # Member removing one operation also succeeds
    reduced = validate_grant_change(test_host, member_ctx, old_ids, ['bot.list'])
    assert reduced == ['bot.list']


# 3. Member 新增高权限勾选项时被拒绝
def test_member_adding_high_privilege_grant_is_rejected(test_host):
    member_ctx = make_context(
        'developer',
        frozenset({Permission.RESOURCE_VIEW.value, Permission.RESOURCE_MANAGE.value}),
    )

    old_ids = ['bot.list']
    # Tries to add model.llm.create which requires provider_secret.manage
    new_ids = ['bot.list', 'model.llm.create']

    with pytest.raises(ApplicationAPIException) as exc_info:
        validate_grant_change(test_host, member_ctx, old_ids, new_ids)
    assert exc_info.value.error.code == 'permission_denied'
    assert exc_info.value.error.status_code == 403
    assert 'model.llm.create' in exc_info.value.error.details['operations']


# 4. 勾选 exposure != 'all' 的操作被拒绝
def test_granting_non_all_exposure_or_invalid_operations_rejected(test_host):
    admin_ctx = make_context('admin')

    # pipeline.migration.preview has exposure == 'assistant'
    with pytest.raises(ApplicationAPIException) as exc_info:
        validate_grant_change(test_host, admin_ctx, [], ['pipeline.migration.preview'])
    assert exc_info.value.error.code == 'invalid_input'
    assert exc_info.value.error.status_code == 400
    assert 'pipeline.migration.preview' in exc_info.value.error.details['operations']

    # agent.debug.stream is streaming / exposure == 'none'
    with pytest.raises(ApplicationAPIException) as exc_info:
        validate_grant_change(test_host, admin_ctx, [], ['agent.debug.stream'])
    assert exc_info.value.error.code == 'invalid_input'
    assert exc_info.value.error.status_code == 400

    # Non-existent operation
    with pytest.raises(ApplicationAPIException) as exc_info:
        validate_grant_change(test_host, admin_ctx, [], ['unknown.nonexistent.op'])
    assert exc_info.value.error.code == 'invalid_input'

    # Wildcard notation rejected
    with pytest.raises(ApplicationAPIException) as exc_info:
        validate_grant_change(test_host, admin_ctx, [], ['bot.*'])
    assert exc_info.value.error.code == 'invalid_input'

    # Non-string item rejected
    with pytest.raises(ApplicationAPIException) as exc_info:
        validate_grant_change(test_host, admin_ctx, [], [123])
    assert exc_info.value.error.code == 'invalid_input'


# 5. 复制流水线时的权限检查
@pytest.mark.asyncio
async def test_copy_pipeline_preferences_do_not_grant_permissions(test_host):
    # Setup mock pipeline service
    ap = SimpleNamespace(
        persistence_mgr=SimpleNamespace(),
        instance_config=SimpleNamespace(data={'system': {'limitation': {'max_pipelines': -1}}}),
        pipeline_mgr=SimpleNamespace(load_pipeline=AsyncMock()),
        ver_mgr=SimpleNamespace(get_current_version=Mock(return_value='1.0.0')),
        application_api=test_host.application_api,
    )

    original_pipeline = SimpleNamespace(
        name='Source Pipeline',
        description='Source description',
        stages=['Stage1'],
        config={},
        extensions_preferences={
            'enable_all_plugins': True,
            'plugins': [],
            'workspace_operations': ['model.llm.create'],
        },
    )

    service = PipelineService(ap)
    service.get_pipelines = AsyncMock(return_value=[])
    ap.persistence_mgr.execute_async = AsyncMock(
        return_value=SimpleNamespace(first=Mock(return_value=original_pipeline))
    )
    service.get_pipeline = AsyncMock(return_value={'uuid': 'copy-123', 'name': 'Source Pipeline (Copy)'})

    # 1) Admin copies: succeeds
    admin_ctx = make_context('admin')
    copy_uuid = await service.copy_pipeline(admin_ctx, 'orig-uuid')
    assert copy_uuid is not None

    member_ctx = make_context(
        'operator',
        frozenset({Permission.RESOURCE_VIEW.value, Permission.RESOURCE_MANAGE.value}),
    )
    assert await service.copy_pipeline(member_ctx, 'orig-uuid') is not None
    inserted = ap.persistence_mgr.execute_async.await_args.args[0].compile().params
    assert inserted['extensions_preferences']['workspace_operations'] == ['model.llm.create']
    with pytest.raises(ApplicationAPIException) as exc_info:
        validate_grant_change(test_host, member_ctx, [], ['model.llm.create'], principal_type=PrincipalType.PLUGIN)
    assert exc_info.value.error.code == 'permission_denied'
    assert exc_info.value.error.status_code == 403


@pytest.mark.parametrize('operation_ids', [['unknown.operation'], ['bot.*'], ['bot.list', 1]])
def test_pipeline_preferences_still_reject_invalid_operations(test_host, operation_ids):
    with pytest.raises(ApplicationAPIException) as exc_info:
        validate_operation_preferences(test_host, make_context('admin'), [], operation_ids)
    assert exc_info.value.error.code == 'invalid_input'


# 6. enable_all_plugins=True 时，工作区操作仍然是空的
def test_enable_all_plugins_does_not_enable_workspace_operations():
    prefs = normalize_extension_preferences({'enable_all_plugins': True})
    assert prefs['enable_all_plugins'] is True
    assert prefs['workspace_operations'] == []

    prefs_with_ops = normalize_extension_preferences(
        {
            'enable_all_plugins': True,
            'workspace_operations': ['bot.list'],
        }
    )
    assert prefs_with_ops['enable_all_plugins'] is True
    assert prefs_with_ops['workspace_operations'] == ['bot.list']


# 7. 目录接口与 grantable 标记
def test_workspace_operations_catalog_and_grantable_flags(test_host):
    admin_ctx = make_context('admin')
    admin_catalog = get_workspace_operations_catalog(test_host, admin_ctx)

    ops = admin_catalog['workspace_operations']
    domains = admin_catalog['domains']

    assert len(ops) > 0
    assert len(domains) > 0

    # Every item has {id, domain, label, summary, risk, permission, grantable}
    for item in ops:
        assert 'id' in item
        assert 'domain' in item
        assert 'label' in item
        assert 'summary' in item
        assert 'risk' in item
        assert 'permission' in item
        assert 'grantable' in item

    # Admin has permission for provider_secret.manage ops
    admin_secret_ops = [op for op in ops if op['permission'] == Permission.PROVIDER_SECRET_MANAGE.value]
    assert len(admin_secret_ops) > 0
    for op in admin_secret_ops:
        assert op['grantable'] is True

    # Member without provider_secret.manage sees grantable == False for secret ops
    member_ctx = make_context('viewer')
    member_catalog = get_workspace_operations_catalog(test_host, member_ctx)
    member_secret_ops = [
        op
        for op in member_catalog['workspace_operations']
        if op['permission'] == Permission.PROVIDER_SECRET_MANAGE.value
    ]
    for op in member_secret_ops:
        assert op['grantable'] is False

    # Resource permission alone does not authorize an incompatible target principal.
    viewer_view_ops = [
        op for op in member_catalog['workspace_operations'] if op['permission'] == Permission.RESOURCE_VIEW.value
    ]
    for op in viewer_view_ops:
        spec = test_host.application_api._operations[op['id']]
        processor_allowed = spec.principals is None or PrincipalType.PROCESSOR in spec.principals
        assert op['grantable'] is processor_allowed

    # Artifact exposure is for explicitly granted installations, never generic processors.
    artifact_ops = [op for op in ops if op['id'].startswith('artifact.')]
    assert {op['id'] for op in artifact_ops} == {
        'artifact.' + name for name in ('create', 'get', 'read', 'read_content', 'retain', 'release', 'delete')
    }
    assert all(op['grantable'] is False for op in artifact_ops)
    with pytest.raises(ApplicationAPIException) as failure:
        validate_grant_change(test_host, admin_ctx, [], ['artifact.get'])
    assert failure.value.error.code == 'invalid_input'
    assert validate_grant_change(
        test_host,
        admin_ctx,
        [],
        ['artifact.get'],
        principal_type=PrincipalType.PLUGIN,
    ) == ['artifact.get']


# 8. A processor must not widen grants, even within its own derived permissions
@pytest.mark.asyncio
async def test_processor_principal_cannot_add_grants(test_host):
    from langbot.pkg.api.application.processor_context import build_processor_request_context

    processor_ctx = await build_processor_request_context(
        test_host,
        workspace_uuid='ws-1',
        processor_kind='pipeline',
        processor_uuid='pipe-1',
        run_id='run-1',
        operation_ids=['pipeline.extensions.update'],
    )
    old = ['pipeline.extensions.update']

    with pytest.raises(ApplicationAPIException) as exc_info:
        validate_grant_change(test_host, processor_ctx, old, [*old, 'bot.delete'])
    assert exc_info.value.error.code == 'permission_denied'
    assert exc_info.value.error.details['operations'] == ['bot.delete']

    # Keeping or removing existing grants is still allowed.
    assert validate_grant_change(test_host, processor_ctx, old, old) == old
    assert validate_grant_change(test_host, processor_ctx, old, []) == []

    catalog = get_workspace_operations_catalog(test_host, processor_ctx)
    assert not any(op['grantable'] for op in catalog['workspace_operations'])


RUNTIME_ID = 'runtime:dev.laptop/opencode'
PLUGIN_ID = 'plugin:qa/runner/default'


def _runner_config(runner_id):
    return {'runner': {'id': runner_id}, 'runner_config': {runner_id: {}}}


def test_runtime_grant_catalog_matches_authorized_principals(test_host):
    from dataclasses import replace

    admin = make_context('admin')
    key = replace(admin, principal=PrincipalContext(principal_type=PrincipalType.API_KEY, api_key_uuid='key'))
    assert not any(op['grantable'] for op in get_workspace_operations_catalog(test_host, key)['workspace_operations'])
    with pytest.raises(ApplicationAPIException) as denied:
        validate_operation_preferences(test_host, key, [], ['bot.list'], runner_id=RUNTIME_ID)
    assert denied.value.error.status_code == 403
    assert validate_operation_preferences(test_host, admin, [], ['bot.list'], runner_id=RUNTIME_ID) == ['bot.list']
    with pytest.raises(ApplicationAPIException) as invalid:
        validate_operation_preferences(test_host, admin, [], ['artifact.get'], runner_id=RUNTIME_ID)
    assert invalid.value.error.status_code == 400


@pytest.mark.asyncio
async def test_runtime_agent_new_grants_checked_existing_grants_preserved(test_host):
    service = AgentService(test_host)
    test_host.runner_registry = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(config_schema=[])))
    test_host.llm_model_service = SimpleNamespace(apply_default_model=AsyncMock(return_value={}))
    test_host.persistence_mgr.execute_async = AsyncMock()
    service._validate_runner_for_agent = AsyncMock()
    ctx = make_context('operator', frozenset({Permission.RESOURCE_VIEW.value, Permission.RESOURCE_MANAGE.value}))
    config = {**_runner_config(RUNTIME_ID), 'allowed_workspace_operations': ['model.llm.create']}
    with pytest.raises(ApplicationAPIException) as denied:
        await service.create_agent(ctx, {'name': 'Direct', 'config': config})
    assert denied.value.error.status_code == 403
    test_host.persistence_mgr.execute_async.assert_not_awaited()

    service._get_agent_row = AsyncMock(return_value=SimpleNamespace(kind='agent', config=config))
    service._write_agent_update = AsyncMock()
    await service.update_agent(ctx, 'agent', {'config': _runner_config(RUNTIME_ID)})
    saved = service._write_agent_update.await_args.args[2]['config']
    assert saved['allowed_workspace_operations'] == ['model.llm.create']
    await service.update_agent(ctx, 'agent', {'config': {**config, 'allowed_workspace_operations': []}})
    assert service._write_agent_update.await_args.args[2]['config']['allowed_workspace_operations'] == []


@pytest.mark.asyncio
@pytest.mark.parametrize('old_id', [PLUGIN_ID, 'runtime:other/opencode', 'runtime:dev.laptop/codex'])
@pytest.mark.parametrize('include_ops', [True, False])
async def test_new_runtime_requires_new_grants_even_if_selection_omitted(test_host, old_id, include_ops):
    ctx = make_context('operator', frozenset({Permission.RESOURCE_VIEW.value, Permission.RESOURCE_MANAGE.value}))
    ops = ['model.llm.create']
    agent = AgentService(test_host)
    agent._validate_runner_for_agent = AsyncMock()
    agent._get_agent_row = AsyncMock(
        return_value=SimpleNamespace(
            kind='agent', config={**_runner_config(old_id), 'allowed_workspace_operations': ops}
        )
    )
    agent._write_agent_update = AsyncMock()
    agent_config = _runner_config(RUNTIME_ID)
    if include_ops:
        agent_config['allowed_workspace_operations'] = ops
    with pytest.raises(ApplicationAPIException) as denied:
        await agent.update_agent(ctx, 'agent', {'config': agent_config})
    assert denied.value.error.status_code == 403
    agent._write_agent_update.assert_not_awaited()

    pipeline = PipelineService(test_host)
    pipeline.get_pipeline = AsyncMock(
        return_value={
            'config': {'ai': _runner_config(old_id)},
            'extensions_preferences': {'workspace_operations': ops},
        }
    )
    update = {'config': {'ai': _runner_config(RUNTIME_ID)}}
    if include_ops:
        update['extensions_preferences'] = {'workspace_operations': ops}
    with pytest.raises(ApplicationAPIException) as denied:
        await pipeline.update_pipeline(ctx, 'pipeline', update)
    assert denied.value.error.status_code == 403


@pytest.mark.asyncio
async def test_runtime_pipeline_grants_checked_on_create_copy_and_extension_edit(test_host):
    ctx = make_context('operator', frozenset({Permission.RESOURCE_VIEW.value, Permission.RESOURCE_MANAGE.value}))
    config = {'ai': _runner_config(RUNTIME_ID)}
    ops = ['model.llm.create']
    test_host.instance_config = SimpleNamespace(data={})
    test_host.ver_mgr = SimpleNamespace(get_current_version=Mock(return_value='1.0.0'))
    source = SimpleNamespace(config=config, extensions_preferences={'workspace_operations': ops})
    test_host.persistence_mgr.execute_async = AsyncMock(return_value=SimpleNamespace(first=Mock(return_value=source)))
    pipeline = PipelineService(test_host)
    with pytest.raises(ApplicationAPIException) as denied:
        await pipeline.create_pipeline(
            ctx,
            {
                'name': 'Direct',
                'config': config,
                'extensions_preferences': {'workspace_operations': ops},
            },
        )
    assert denied.value.error.status_code == 403
    test_host.persistence_mgr.execute_async.assert_not_awaited()
    with pytest.raises(ApplicationAPIException) as denied:
        await pipeline.copy_pipeline(ctx, 'source')
    assert denied.value.error.status_code == 403
    source.extensions_preferences = {}
    with pytest.raises(ApplicationAPIException) as denied:
        await pipeline.update_pipeline_extensions(ctx, 'source', [], workspace_operations=ops)
    assert denied.value.error.status_code == 403
    assert test_host.persistence_mgr.execute_async.await_count == 2  # Only the two SELECTs.


@pytest.mark.asyncio
async def test_runtime_pipeline_catalog_uses_editor_permissions_with_plugin_runtime_offline(test_host):
    test_host.plugin_connector = SimpleNamespace(runtime_online=False, validate_workspace_context=AsyncMock())
    test_host.skill_service = SimpleNamespace(list_skills=AsyncMock(return_value=[]))
    test_host.mcp_service = SimpleNamespace(get_mcp_servers=AsyncMock(return_value=[]))
    service = PipelineService(test_host)
    service.get_pipeline = AsyncMock(return_value={'config': {'ai': _runner_config(RUNTIME_ID)}})
    for role, expected in [('admin', True), ('viewer', False)]:
        ctx = make_context(role)
        data = await service.get_pipeline_extensions(ctx, 'pipeline')
        test_host.plugin_connector.validate_workspace_context.assert_awaited_with(ctx)
        catalog = {op['id']: op['grantable'] for op in data['available_workspace_operations']}
        assert catalog['model.llm.create'] is expected
        assert not catalog['artifact.get']
        assert data['workspace_operations'] == []


@pytest.mark.asyncio
async def test_unchanged_runtime_can_be_edited_offline_but_rebinding_still_requires_a_live_runner(test_host):
    from langbot.pkg.agent.runner.errors import RunnerNotFoundError

    service = AgentService(test_host)
    test_host.runner_registry = SimpleNamespace(get=AsyncMock(side_effect=RunnerNotFoundError(RUNTIME_ID)))
    ctx = make_context('operator', frozenset({Permission.RESOURCE_VIEW.value, Permission.RESOURCE_MANAGE.value}))
    service._get_agent_row = AsyncMock(return_value=SimpleNamespace(kind='agent', config=_runner_config(RUNTIME_ID)))
    service._write_agent_update = AsyncMock()
    config = _runner_config(RUNTIME_ID)
    config['runner_config'][RUNTIME_ID] = {'timeout': 125}
    await service.update_agent(ctx, 'agent', {'config': config, 'name': 'Updated while offline'})
    saved = service._write_agent_update.await_args.args[2]
    assert saved['config']['runner_config'][RUNTIME_ID]['timeout'] == 125
    assert saved['component_ref'] == RUNTIME_ID
    with pytest.raises(ValueError):
        await service.update_agent(ctx, 'agent', {'config': _runner_config('runtime:other/opencode')})
    service._write_agent_update.assert_awaited_once()
