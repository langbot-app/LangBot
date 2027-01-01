from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock
from dataclasses import replace

import pytest
from langbot_plugin.api.entities.permissions import Capability
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction

from langbot.pkg.api.application.contracts import ApplicationAPIException, Input, Operation
from langbot.pkg.api.application.execution import EXECUTION_OPERATIONS
from langbot.pkg.api.application.plugin_capabilities import (
    ACTION_CAPABILITIES,
    APPLICATION_ACTIONS,
    BINARY_STORAGE_ACTIONS,
    CAPABILITY_ACTIONS,
    CAPABILITY_PERMISSIONS,
    CONTEXT_ACTIONS,
    COMPATIBILITY_DEFAULT_GRANTS,
    LEGACY_CAPABILITIES,
)
from langbot.pkg.api.application.plugin_permissions import (
    auto_confirm_declared,
    change_permissions,
    describe_permissions,
    effective_grants,
    expand_declaration,
    permission_status,
    read_declaration,
)
from langbot.pkg.api.application.tool_grants import validate_grant_change
from langbot.pkg.api.authz import Permission, permissions_for_role
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.application.plugin_operations import install_marketplace_task
from langbot.pkg.core.taskmgr import TaskContext


def context(role='developer', principal=PrincipalType.ACCOUNT):
    return RequestContext(
        'instance',
        1,
        'request',
        'test',
        PrincipalContext(principal, account_uuid='member'),
        WorkspaceContext('workspace', None, role, permissions_for_role(role)),
    )


@pytest.fixture
def app():
    operations = {
        name: Operation(name, permission, AsyncMock(), Input, dict)
        for name, permission in [
            ('stats.basic', Permission.RESOURCE_VIEW),
            ('bot.list', Permission.RESOURCE_VIEW),
            ('bot.get', Permission.RESOURCE_VIEW),
        ]
    }
    return SimpleNamespace(
        application_api=SimpleNamespace(_operations=operations),
        persistence_mgr=SimpleNamespace(execute_async=AsyncMock(return_value=SimpleNamespace(rowcount=1))),
        plugin_connector=SimpleNamespace(activate_permission_installation=AsyncMock()),
    )


def installation(declaration=None, grants=None, snapshot=None, enabled=True):
    return SimpleNamespace(
        installation_uuid='install',
        runtime_revision=1,
        permission_declaration=declaration,
        permission_grants=grants,
        permission_snapshot=snapshot,
        enabled=enabled,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('auto_confirm', [False, True])
@pytest.mark.parametrize('principal', [PrincipalType.ACCOUNT, PrincipalType.API_KEY])
async def test_marketplace_install_confirmation_is_explicit(app, auto_confirm, principal):
    declaration = {'workspace_operations': ['stats.basic'], 'capabilities': ['models.invoke']}
    setting = installation(declaration, {}, enabled=False)
    app.plugin_connector.install_plugin = AsyncMock()
    app.plugin_connector._setting_for_plugin = AsyncMock(return_value=(None, setting))
    await install_marketplace_task(
        app,
        context(principal=principal),
        {
            'plugin_author': 'test',
            'plugin_name': 'Runner',
            'auto_confirm_permissions': auto_confirm,
        },
        TaskContext.new(),
    )
    assert setting.enabled is auto_confirm
    assert describe_permissions(app, context(), setting)['pending_confirmation'] is not auto_confirm
    assert setting.permission_grants == (declaration if auto_confirm else {})
    assert 'auto_confirm_permissions' not in app.plugin_connector.install_plugin.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize('principal', [PrincipalType.PLUGIN])
async def test_marketplace_install_cannot_auto_confirm_nonmember(app, principal):
    setting = installation({'capabilities': ['models.invoke']}, {}, enabled=False)
    app.plugin_connector.install_plugin = AsyncMock()
    app.plugin_connector._setting_for_plugin = AsyncMock(return_value=(None, setting))
    task = TaskContext.new()
    with pytest.raises(ApplicationAPIException) as error:
        await install_marketplace_task(
            app,
            context(principal=principal),
            {
                'plugin_author': 'test',
                'plugin_name': 'Runner',
                'auto_confirm_permissions': True,
            },
            task,
        )
    assert error.value.error.code == 'permission_denied'
    assert task.metadata['permission_confirmation_error']['code'] == 'permission_denied'
    assert not setting.enabled and setting.permission_grants == {} and setting.permission_snapshot is None
    app.plugin_connector.activate_permission_installation.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('compat', [False, True])
async def test_api_key_confirms_declared_and_compat_permissions(app, compat):
    declaration = None if compat else {'workspace_operations': ['stats.basic'], 'capabilities': ['models.invoke']}
    setting = installation(declaration, {}, enabled=False)
    ctx = context(principal=PrincipalType.API_KEY)
    before = describe_permissions(app, ctx, setting)
    assert before['can_confirm'] and before['pending_confirmation']
    assert all(row['grantable'] for row in before['permissions'])
    requested = expand_declaration(app, declaration)
    result = await change_permissions(app, ctx, setting, **requested, confirm=True)
    assert result['enabled'] and not result['pending_confirmation']
    app.plugin_connector.activate_permission_installation.assert_awaited_once_with(ctx, setting)


@pytest.mark.asyncio
@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize(
    'category,name,missing',
    [
        ('workspace_operations', 'stats.basic', Permission.RESOURCE_VIEW),
        ('capabilities', 'models.invoke', Permission.RUNTIME_OPERATE),
    ],
)
async def test_api_key_cannot_confirm_permissions_it_lacks(app, existing, category, name, missing):
    declaration = {'workspace_operations': [], 'capabilities': []}
    declaration[category] = [name]
    setting = installation(declaration, declaration if existing else {}, enabled=False)
    ctx = context(principal=PrincipalType.API_KEY)
    ctx = replace(ctx, workspace=replace(ctx.workspace, permissions=ctx.workspace.permissions - {missing}))
    assert not describe_permissions(app, ctx, setting)['permissions'][0]['grantable']
    with pytest.raises(ApplicationAPIException) as error:
        await change_permissions(app, ctx, setting, **declaration, confirm=True)
    assert error.value.error.code == 'permission_denied'
    app.persistence_mgr.execute_async.assert_not_awaited()
    app.plugin_connector.activate_permission_installation.assert_not_awaited()


@pytest.mark.asyncio
async def test_api_key_confirmation_requires_resource_manage(app):
    from langbot.pkg.api.authz import PermissionDeniedError

    with pytest.raises(PermissionDeniedError):
        await change_permissions(
            app,
            context('viewer', PrincipalType.API_KEY),
            installation({}, {}, enabled=False),
            workspace_operations=[],
            capabilities=[],
            confirm=True,
        )
    app.persistence_mgr.execute_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_api_key_compat_confirmation_requires_all_permissions(app):
    with pytest.raises(ApplicationAPIException) as error:
        await change_permissions(
            app,
            context(principal=PrincipalType.API_KEY),
            installation(enabled=False),
            workspace_operations=[],
            capabilities=[],
            confirm=True,
        )
    assert error.value.error.code == 'invalid_input'
    app.persistence_mgr.execute_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_api_key_compat_confirmation_respects_permission_ceiling(app):
    ctx = context(principal=PrincipalType.API_KEY)
    ctx = replace(ctx, workspace=replace(ctx.workspace, permissions={Permission.RESOURCE_MANAGE}))
    with pytest.raises(ApplicationAPIException) as error:
        await change_permissions(
            app,
            ctx,
            installation(enabled=False),
            workspace_operations=[],
            capabilities=sorted(LEGACY_CAPABILITIES),
            confirm=True,
        )
    assert error.value.error.code == 'permission_denied'
    app.persistence_mgr.execute_async.assert_not_awaited()


def test_api_key_cannot_grant_processor_operations(app):
    with pytest.raises(ApplicationAPIException) as error:
        validate_grant_change(app, context(principal=PrincipalType.API_KEY), [], ['stats.basic'])
    assert error.value.error.code == 'permission_denied'


@pytest.mark.asyncio
async def test_marketplace_auto_confirmation_respects_member_ceiling(app):
    setting = installation({'capabilities': ['models.invoke']}, {}, enabled=False)
    app.plugin_connector.install_plugin = AsyncMock()
    app.plugin_connector._setting_for_plugin = AsyncMock(return_value=(None, setting))
    ctx = context()
    ctx = replace(ctx, workspace=replace(ctx.workspace, permissions=frozenset({Permission.RESOURCE_MANAGE})))
    task = TaskContext.new()
    with pytest.raises(ApplicationAPIException) as error:
        await install_marketplace_task(
            app,
            ctx,
            {
                'plugin_author': 'test',
                'plugin_name': 'Runner',
                'auto_confirm_permissions': True,
            },
            task,
        )
    assert error.value.error.details['denied_capabilities'] == ['models.invoke']
    assert task.metadata['permission_confirmation_error']['details']['denied_capabilities'] == ['models.invoke']
    assert not setting.enabled and setting.permission_grants == {} and setting.permission_snapshot is None
    app.plugin_connector.activate_permission_installation.assert_not_awaited()


def test_capability_and_action_catalogs_are_complete():
    assert set(get_args(Capability)) == set(CAPABILITY_PERMISSIONS) == set(CAPABILITY_ACTIONS)
    assert set(CAPABILITY_PERMISSIONS) - LEGACY_CAPABILITIES == {
        'agent.context',
        'agent.context.query',
        'schedule.sandbox',
        'schedule.plugin_tools',
    }
    assert not CAPABILITY_ACTIONS['agent.context']
    actions = [action.value for group in CAPABILITY_ACTIONS.values() for action in group]
    assert len(actions) == len(set(actions))
    assert not (set(actions) & CONTEXT_ACTIONS)
    assert set(actions) | CONTEXT_ACTIONS | APPLICATION_ACTIONS == {
        action.value for action in PluginToRuntimeAction if action is not PluginToRuntimeAction.REGISTER_PLUGIN
    } | ({operation.action for operation in EXECUTION_OPERATIONS} - BINARY_STORAGE_ACTIONS)
    assert ACTION_CAPABILITIES[PluginToRuntimeAction.CALL_TOOL.value] == 'plugin_tools'


@pytest.mark.asyncio
@pytest.mark.parametrize('capability', ['schedule.sandbox', 'schedule.plugin_tools'])
async def test_schedule_capability_only_delegates_to_the_agent(app, monkeypatch, capability):
    from langbot.pkg.api.application import plugin_permissions

    declared = {'capabilities': [capability]}
    setting = installation(declared)
    (item,) = describe_permissions(app, context(), setting)['permissions']
    assert item['risk'] == 'dangerous' and not item['granted']
    assert item['required_permissions'] == [Permission.RUNTIME_OPERATE]
    assert not CAPABILITY_ACTIONS[capability]
    if capability == 'schedule.plugin_tools':
        assert item['opt_in'] is True
    setting.permission_grants = declared
    assert effective_grants(app, setting)['capabilities'] == [capability]

    binding = SimpleNamespace(workspace_uuid='workspace', installation_uuid='install')
    monkeypatch.setattr(plugin_permissions, 'load_installation', AsyncMock(return_value=setting))
    app.tool_mgr = SimpleNamespace(
        get_resolved_tool_catalog=AsyncMock(return_value=[dict(name='exec', source='builtin')])
    )
    app.plugin_connector._runtime_handler = lambda: SimpleNamespace(_execution_context=lambda value: value)
    for action in (*CAPABILITY_ACTIONS['sandbox'], PluginToRuntimeAction.CALL_TOOL):
        with pytest.raises(ApplicationAPIException) as error:
            await plugin_permissions.authorize_action(
                app, binding, action.value, {'tool_name': 'exec', 'run_id': 'run'}
            )
        assert error.value.error.details['denied_capabilities'] == ['sandbox']


def test_workflow_wildcard_keeps_existing_grants_without_live_run():
    from langbot.pkg.api.application import ApplicationAPI

    app = SimpleNamespace(application_api=ApplicationAPI(None))
    grants = expand_declaration(app, {'workspace_operations': ['workflow.*']})['workspace_operations']
    assert 'workflow.test' in grants and 'workflow.execution.get' in grants
    for private in ('workflow.run', 'workflow.dispatch.receipt'):
        assert private not in grants
        with pytest.raises(ApplicationAPIException):
            expand_declaration(app, {'workspace_operations': [private]})


def test_missing_and_empty_declarations_are_distinct(app):
    assert read_declaration({'spec': {}}) is None
    strict = read_declaration({'spec': {'permissions': {}}})
    assert effective_grants(app, installation(strict)) == {'workspace_operations': [], 'capabilities': []}
    assert effective_grants(app, installation()) == {
        'workspace_operations': [],
        'capabilities': sorted(LEGACY_CAPABILITIES),
    }
    assert effective_grants(app, installation(grants={}, enabled=False)) == {
        'workspace_operations': [],
        'capabilities': [],
    }


def test_public_catalog_excludes_private_operations_and_requires_concrete_grants(app):
    operations = app.application_api._operations
    operations['bot.delete'] = Operation(
        'bot.delete', Permission.RESOURCE_MANAGE, AsyncMock(), Input, dict, side_effect=True
    )
    operations['bot.get'] = replace(operations['bot.get'], streaming=True)
    operations['stats.basic'] = replace(operations['stats.basic'], principals=frozenset({PrincipalType.ACCOUNT}))
    operations['schedule.self.get'] = Operation(
        'schedule.self.get',
        Permission.RESOURCE_VIEW,
        AsyncMock(),
        Input,
        dict,
        principals=frozenset({PrincipalType.PLUGIN}),
    )
    assert expand_declaration(app, {'workspace_operations': ['*']})['workspace_operations'] == [
        'bot.delete',
        'bot.list',
    ]
    for invalid in (['bot.*'], ['*', 'bot.list'], ['unknown.*']):
        with pytest.raises(ApplicationAPIException):
            expand_declaration(app, {'workspace_operations': invalid})


def test_delegation_is_available_only_to_explicit_installation_grants():
    from langbot.pkg.api.application.api import ApplicationAPI
    from langbot.pkg.api.application.granted_operations import granted_operation

    app = SimpleNamespace(application_api=ApplicationAPI(None))
    ids = ['agent.delegation.cancel', 'agent.delegation.receipt', 'agent.delegation.submit']
    assert set(ids).isdisjoint(expand_declaration(app, {'workspace_operations': ['*']})['workspace_operations'])
    # The Agent domain also includes a streaming operation, so its wildcard is invalid.
    for pattern in ('agent.*', 'agent.delegation.*'):
        with pytest.raises(ApplicationAPIException):
            expand_declaration(app, {'workspace_operations': [pattern]})
    assert expand_declaration(app, {'workspace_operations': ids})['workspace_operations'] == ids
    for principal in (PrincipalType.PLUGIN, PrincipalType.ACCOUNT, PrincipalType.API_KEY, PrincipalType.PROCESSOR):
        caller = replace(context(principal=principal), allowed_operation_ids=frozenset(ids))
        for name in ids:
            allowed = granted_operation(app, caller, name, consumer='processor')
            assert (allowed is not None) == (principal == PrincipalType.PLUGIN)
            assert not granted_operation(app, caller, name, consumer='assistant')


@pytest.mark.asyncio
async def test_quick_install_requires_explicit_delegation_consent(app):
    from langbot.pkg.api.application.api import ApplicationAPI

    app.application_api = ApplicationAPI(None)
    selected = ['agent.delegation.receipt', 'agent.delegation.submit', 'agent.list']
    setting = installation({'workspace_operations': selected}, {}, enabled=False)
    result = await auto_confirm_declared(app, context(), setting)
    assert result['grants']['workspace_operations'] == ['agent.list']
    await change_permissions(app, context(), setting, workspace_operations=selected, capabilities=[], confirm=True)
    result = await auto_confirm_declared(app, context(), setting)
    assert result['grants']['workspace_operations'] == selected


@pytest.mark.asyncio
async def test_quick_install_never_opts_in_to_team_memory(app):
    selected = ['agent.context.query', 'schedule.plugin_tools', 'schedule.sandbox']
    setting = installation({'capabilities': selected}, {}, enabled=False)
    member = context()
    result = await auto_confirm_declared(app, member, setting)
    assert result['grants']['capabilities'] == ['schedule.sandbox']
    await change_permissions(app, member, setting, workspace_operations=[], capabilities=selected, confirm=True)
    result = await auto_confirm_declared(app, member, setting)
    assert result['grants']['capabilities'] == selected


@pytest.mark.asyncio
async def test_catalog_auto_confirmation_preserves_only_selected_operations(app):
    setting = installation({'workspace_operations': ['*'], 'capabilities': ['sandbox']}, {}, enabled=False)
    member = context()
    state = await auto_confirm_declared(app, member, setting)
    assert state['grants'] == {'workspace_operations': [], 'capabilities': ['sandbox']}
    assert all(row.get('opt_in', False) == (row['category'] == 'workspace_operations') for row in state['permissions'])
    with pytest.raises(ApplicationAPIException):
        await change_permissions(app, member, setting, workspace_operations=['*'], capabilities=[], confirm=True)
    await change_permissions(
        app, member, setting, workspace_operations=['bot.list'], capabilities=['sandbox'], confirm=True
    )
    app.application_api._operations['bot.delete'] = Operation(
        'bot.delete', Permission.RESOURCE_MANAGE, AsyncMock(), Input, dict, side_effect=True
    )
    state = await auto_confirm_declared(app, member, setting)
    assert state['grants']['workspace_operations'] == ['bot.list']
    assert any(row['id'] == 'bot.delete' and not row['granted'] for row in state['permissions'])
    assert not state['pending_confirmation']


def test_wildcard_is_a_confirmation_time_snapshot(app):
    declaration = {'workspace_operations': ['bot.*'], 'capabilities': []}
    snapshot = expand_declaration(app, declaration)
    setting = installation(declaration, snapshot, snapshot)
    app.application_api._operations['bot.delete'] = Operation(
        'bot.delete', Permission.RESOURCE_MANAGE, AsyncMock(), Input, dict
    )
    assert 'bot.delete' not in effective_grants(app, setting)['workspace_operations']
    assert describe_permissions(app, context(), setting)['pending_confirmation']


@pytest.mark.parametrize(
    'principal',
    [
        PrincipalType.PLUGIN,
        PrincipalType.PROCESSOR,
        PrincipalType.SYSTEM,
        PrincipalType.PUBLIC_BOT,
    ],
)
def test_nonhuman_principals_cannot_add_grants(app, principal):
    with pytest.raises(ApplicationAPIException) as error:
        validate_grant_change(
            app, context(principal=principal), [], ['stats.basic'], principal_type=PrincipalType.PLUGIN
        )
    assert error.value.error.code == 'permission_denied'
    assert validate_grant_change(app, context(principal=principal), ['stats.basic'], []) == []


def test_capability_ceiling_checks_every_permission(app):
    with pytest.raises(ApplicationAPIException) as error:
        validate_grant_change(app, context('operator'), [], [], new_capabilities=['bot.platform_api'])
    assert error.value.error.details['denied_capabilities'] == ['bot.platform_api']
    validate_grant_change(app, context(), [], [], new_capabilities=list(LEGACY_CAPABILITIES))


@pytest.mark.asyncio
async def test_confirmation_revocation_and_upgrade(app):
    declaration = {'workspace_operations': ['stats.basic'], 'capabilities': ['models.invoke']}
    setting = installation(declaration, {}, enabled=False)
    result = await change_permissions(
        app, context(), setting, workspace_operations=['stats.basic'], capabilities=[], confirm=True
    )
    assert result['enabled'] and not result['pending_confirmation']
    assert effective_grants(app, setting)['workspace_operations'] == ['stats.basic']
    await change_permissions(
        app, context(principal=PrincipalType.API_KEY), setting, workspace_operations=[], capabilities=[], confirm=False
    )
    assert effective_grants(app, setting)['workspace_operations'] == []
    assert not describe_permissions(app, context(), setting)['pending_confirmation']
    setting.permission_declaration['workspace_operations'].append('bot.list')
    assert describe_permissions(app, context(), setting)['pending_confirmation']
    assert 'bot.list' not in effective_grants(app, setting)['workspace_operations']


@pytest.mark.asyncio
async def test_compatibility_requires_all_capabilities_then_allows_revocation(app):
    setting = installation(grants={}, enabled=False)
    with pytest.raises(ApplicationAPIException):
        await change_permissions(
            app, context(), setting, workspace_operations=[], capabilities=['models.invoke'], confirm=True
        )
    await change_permissions(
        app, context(), setting, workspace_operations=[], capabilities=sorted(LEGACY_CAPABILITIES), confirm=True
    )
    await change_permissions(
        app, context(), setting, workspace_operations=[], capabilities=['models.invoke'], confirm=False
    )
    assert effective_grants(app, setting)['capabilities'] == ['models.invoke']


@pytest.mark.asyncio
async def test_api_key_can_confirm_an_empty_declaration(app):
    setting = installation({'workspace_operations': [], 'capabilities': []}, {}, enabled=False)
    assert describe_permissions(app, context(principal=PrincipalType.API_KEY), setting)['can_confirm'] is True
    assert describe_permissions(app, context(), setting)['can_confirm'] is True
    result = await change_permissions(
        app,
        context(principal=PrincipalType.API_KEY),
        setting,
        workspace_operations=[],
        capabilities=[],
        confirm=True,
    )
    assert result['enabled'] and not result['pending_confirmation']


@pytest.mark.asyncio
async def test_file_sqlite_installation_reads_are_live_and_workspace_bound(tmp_path):
    import sqlalchemy as sa

    from langbot.pkg.api.application.plugin_permissions import load_installation
    from langbot.pkg.entity.persistence.plugin import PluginSetting
    from langbot.pkg.persistence.databases.sqlite import SQLiteDatabaseManager
    from langbot.pkg.persistence.mgr import PersistenceManager
    from langbot.pkg.persistence.repositories.plugin_settings import workspace_settings
    from langbot.pkg.persistence.tenant_uow import CrossScopeTransactionError

    config = {'database': {'sqlite': {'path': str(tmp_path / 'settings.db')}}}
    app = SimpleNamespace(instance_config=SimpleNamespace(data=config))
    app.persistence_mgr = manager = PersistenceManager(app)
    manager.db = SQLiteDatabaseManager(app)
    await manager.db.initialize()
    engine = manager.get_db_engine()

    async def read(enabled_only=False):
        return await load_installation(app, 'ws', 'a', enabled_only=enabled_only)

    async def directory():
        return [entry.installation_uuid for entry in await workspace_settings(manager, 'ws')]

    try:
        async with engine.begin() as conn:
            await conn.run_sync(PluginSetting.__table__.create)
            for key, workspace, priority in [('a', 'ws', 1), ('b', 'ws', 2), ('c', 'other', 3)]:
                await conn.execute(
                    sa.insert(PluginSetting).values(
                        installation_uuid=key,
                        workspace_uuid=workspace,
                        plugin_author='author',
                        plugin_name=key,
                        priority=priority,
                    )
                )
        target = PluginSetting.installation_uuid == 'a'
        async with manager.tenant_scope('ws'):
            assert (await read(True)).enabled is True
            assert (await read()).plugin_name == 'a'
            assert await directory() == ['b', 'a']
            with pytest.raises(ApplicationAPIException):
                await load_installation(app, 'ws', 'c')
            async with engine.begin() as conn:
                await conn.execute(sa.update(PluginSetting).where(target).values(enabled=False, priority=5))
            assert (await read(True)).enabled is False
            assert (await read()).enabled is False
            assert await directory() == ['a', 'b']
            async with manager.tenant_uow('ws') as uow:
                await uow.execute(sa.delete(PluginSetting).where(PluginSetting.workspace_uuid == 'ws', target))
                with pytest.raises(ApplicationAPIException):
                    await read(True)
                assert await directory() == ['b']
            with pytest.raises(ApplicationAPIException):
                await read()
        async with manager.tenant_scope('other'):
            with pytest.raises(CrossScopeTransactionError):
                await directory()
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_run_get_reads_only_live_enabled_flag_for_this_workspace(app):
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import create_async_engine

    from langbot.pkg.api.application.plugin_permissions import authorize_action
    from langbot.pkg.entity.persistence.plugin import PluginSetting

    binding = SimpleNamespace(workspace_uuid='workspace', installation_uuid='install')
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        async with engine.begin() as conn:
            await conn.run_sync(PluginSetting.__table__.create)
            await conn.execute(
                sa.insert(PluginSetting).values(
                    workspace_uuid='workspace', installation_uuid='install', plugin_author='author', plugin_name='name'
                )
            )
            app.persistence_mgr.execute_async = AsyncMock(wraps=conn.execute)
            await authorize_action(app, binding, PluginToRuntimeAction.RUN_GET.value, {})
            statement = app.persistence_mgr.execute_async.await_args.args[0]
            assert list(statement.selected_columns.keys()) == ['enabled']
            await conn.execute(sa.update(PluginSetting).values(enabled=False))
            with pytest.raises(ApplicationAPIException) as disabled:
                await authorize_action(app, binding, PluginToRuntimeAction.RUN_GET.value, {})
            assert disabled.value.error.status_code == 403
            binding.workspace_uuid = 'other'
            with pytest.raises(ApplicationAPIException) as missing:
                await authorize_action(app, binding, PluginToRuntimeAction.RUN_GET.value, {})
            assert missing.value.error.status_code == 404
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_run_get_coalesces_live_checks_without_reusing_revoked_access(app, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import create_async_engine

    from langbot.pkg.api.application.plugin_permissions import authorize_action
    from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
    from langbot.pkg.entity.persistence.plugin import PluginSetting
    from langbot.pkg.operation_trace import service as trace
    from langbot.pkg.persistence.mgr import PersistenceManager

    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    manager = app.persistence_mgr = PersistenceManager(app)
    manager.db = SimpleNamespace(name='postgresql', get_engine=lambda: engine)
    monkeypatch.setattr(trace, '_global_enabled', False)
    service = trace.WorkspaceSettingsService(app)
    tenant_uow = manager.tenant_uow

    @asynccontextmanager
    async def checkout(workspace):
        # Yield during checkout as PostgreSQL does, then execute the real queries on SQLite.
        await asyncio.sleep(0)
        async with tenant_uow(workspace) as uow:
            yield uow

    async def check(installation_uuid):
        binding = SimpleNamespace(workspace_uuid='ws', installation_uuid=installation_uuid)
        async with manager.tenant_scope('ws'):
            try:
                await authorize_action(app, binding, PluginToRuntimeAction.RUN_GET.value, {})
            except ApplicationAPIException as exc:
                return exc.error.status_code
            return 200

    try:
        async with engine.begin() as conn:
            await conn.run_sync(PluginSetting.__table__.create)
            await conn.run_sync(WorkspaceMetadata.__table__.create)
            await conn.execute(
                sa.insert(PluginSetting),
                [dict(workspace_uuid='ws', installation_uuid=k, plugin_author='a', plugin_name=k) for k in ('a', 'b')],
            )
        monkeypatch.setattr(engine.sync_engine.dialect, 'default_isolation_level', 'READ COMMITTED')
        monkeypatch.setattr(manager, 'tenant_uow', checkout)
        reads = []

        @sa.event.listens_for(engine.sync_engine, 'before_cursor_execute')
        def capture(conn, cursor, sql, params, ctx, many):
            if sql.startswith('SELECT'):
                reads.append(sql)

        async def verify(expected, level):
            reads.clear()
            assert await asyncio.gather(check('a'), check('b'), check('missing')) == [expected, 200, 404]
            assert len(reads) == 1
            levels = await asyncio.gather(service.get_configured_level('ws'), service.get_configured_level('ws'))
            assert levels == [level, level]
            assert len(reads) == 2

        await verify(200, trace.OPERATION_LEVEL_NONE)
        async with engine.begin() as conn:
            revoke = sa.update(PluginSetting).where(PluginSetting.installation_uuid == 'a').values(enabled=False)
            await conn.execute(revoke)
            await conn.execute(
                sa.insert(WorkspaceMetadata).values(
                    workspace_uuid='ws', key=trace.OPERATION_LEVEL_KEY, value=str(trace.OPERATION_LEVEL_READ)
                )
            )
        await verify(403, trace.OPERATION_LEVEL_READ)

        # Reuse the same query across differently sized batches and scopes.
        key = trace.OPERATION_LEVEL_KEY
        read = manager.read_workspace_metadata
        level = str(trace.OPERATION_LEVEL_READ)
        async with engine.begin() as conn:
            await conn.execute(sa.insert(WorkspaceMetadata).values(workspace_uuid='other', key=key, value='other'))
        reads.clear()
        assert await asyncio.gather(read('ws', key), read('ws', 'missing')) == [level, None]
        assert len(reads) == 1
        assert await read('other', key) == 'other'
        assert await read('ws', key) == level
        async with manager.tenant_uow('ws') as uow:
            # An active transaction must see its own uncommitted edit.
            await uow.execute(
                sa.update(WorkspaceMetadata)
                .where(WorkspaceMetadata.workspace_uuid == 'ws', WorkspaceMetadata.key == key)
                .values(value='new')
            )
            assert await read('ws', key) == 'new'
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_protocol_capabilities_and_cross_workspace_bot_are_enforced(app, monkeypatch):
    from langbot.pkg.api.application import plugin_permissions

    binding = SimpleNamespace(workspace_uuid='workspace', installation_uuid='install')
    setting = installation({'workspace_operations': [], 'capabilities': ['bot.read']}, {'capabilities': ['bot.read']})
    monkeypatch.setattr(plugin_permissions, 'load_installation', AsyncMock(return_value=setting))
    await plugin_permissions.authorize_action(app, binding, PluginToRuntimeAction.GET_BOTS.value, {})
    with pytest.raises(ApplicationAPIException) as error:
        await plugin_permissions.authorize_action(app, binding, PluginToRuntimeAction.INVOKE_LLM.value, {})
    assert error.value.error.details['denied_capabilities'] == ['models.invoke']
    app.persistence_mgr.execute_async.return_value = SimpleNamespace(first=lambda: None)
    with pytest.raises(ApplicationAPIException) as error:
        await plugin_permissions.authorize_action(
            app, binding, PluginToRuntimeAction.GET_BOT_INFO.value, {'bot_uuid': 'foreign'}
        )
    assert error.value.error.code == 'permission_denied'
    setting.enabled = False
    with pytest.raises(ApplicationAPIException):
        await plugin_permissions.authorize_action(
            app, binding, PluginToRuntimeAction.EVENT_GET.value, {'run_id': 'run'}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize('granted', [True, False])
@pytest.mark.parametrize('action', ['send_message', 'delete_message', 'call_platform_api'])
async def test_standard_send_uses_message_capability_without_generic_platform_access(app, monkeypatch, granted, action):
    from langbot.pkg.api.application import plugin_permissions

    capabilities = ['bot.message.send'] if granted else []
    declaration = {'workspace_operations': [], 'capabilities': capabilities}
    monkeypatch.setattr(
        plugin_permissions, 'load_installation', AsyncMock(return_value=installation(declaration, declaration))
    )
    app.persistence_mgr.execute_async.return_value = SimpleNamespace(first=lambda: ('bot',))
    binding = SimpleNamespace(workspace_uuid='workspace', installation_uuid='install')
    data = {'run_id': 'run', 'bot_uuid': 'bot', 'action': action}
    if action == 'send_message' and granted:
        await plugin_permissions.authorize_action(app, binding, PluginToRuntimeAction.CALL_PLATFORM_API.value, data)
    else:
        with pytest.raises(ApplicationAPIException) as error:
            await plugin_permissions.authorize_action(app, binding, PluginToRuntimeAction.CALL_PLATFORM_API.value, data)
        expected = 'bot.message.send' if action == 'send_message' else 'bot.platform_api'
        assert error.value.error.details['denied_capabilities'] == [expected]


@pytest.mark.asyncio
async def test_platform_tool_fallback_does_not_bypass_installation_grants(app, monkeypatch):
    from langbot.pkg.api.application import plugin_permissions
    from langbot.pkg.agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME

    binding = SimpleNamespace(workspace_uuid='workspace', installation_uuid='install')
    setting = installation({'workspace_operations': [], 'capabilities': []}, {})
    monkeypatch.setattr(plugin_permissions, 'load_installation', AsyncMock(return_value=setting))
    app.tool_mgr = SimpleNamespace(get_resolved_tool_catalog=AsyncMock(return_value=[]))
    app.plugin_connector._runtime_handler = lambda: SimpleNamespace(_execution_context=lambda value: value)
    tool = next(item for item in PLATFORM_TOOLS_BY_NAME.values() if item.scope == 'platform')
    with pytest.raises(ApplicationAPIException) as error:
        await plugin_permissions.authorize_action(
            app, binding, PluginToRuntimeAction.CALL_TOOL.value, {'run_id': 'run', 'tool_name': tool.name}
        )
    assert error.value.error.code == 'permission_denied'
    with pytest.raises(ApplicationAPIException) as error:
        await plugin_permissions.authorize_action(
            app, binding, PluginToRuntimeAction.CALL_TOOL.value, {'run_id': 'run', 'tool_name': 'unknown'}
        )
    assert error.value.error.code == 'not_found'


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['native', 'builtin'])
async def test_native_sandbox_tools_require_the_sandbox_capability(app, monkeypatch, source):
    from langbot.pkg.api.application import plugin_permissions

    binding = SimpleNamespace(workspace_uuid='workspace', installation_uuid='install')
    catalog = [{'name': 'exec', 'source': source, 'source_id': None}]
    app.tool_mgr = SimpleNamespace(get_resolved_tool_catalog=AsyncMock(return_value=catalog))
    app.plugin_connector._runtime_handler = lambda: SimpleNamespace(_execution_context=lambda value: value)
    data = {'run_id': 'run', 'tool_name': 'exec'}

    denied = installation({'workspace_operations': [], 'capabilities': ['sandbox']}, {'capabilities': []})
    monkeypatch.setattr(plugin_permissions, 'load_installation', AsyncMock(return_value=denied))
    with pytest.raises(ApplicationAPIException) as error:
        await plugin_permissions.authorize_action(app, binding, PluginToRuntimeAction.CALL_TOOL.value, dict(data))
    assert error.value.error.details['denied_capabilities'] == ['sandbox']

    granted = installation({'workspace_operations': [], 'capabilities': ['sandbox']}, {'capabilities': ['sandbox']})
    monkeypatch.setattr(plugin_permissions, 'load_installation', AsyncMock(return_value=granted))
    await plugin_permissions.authorize_action(app, binding, PluginToRuntimeAction.CALL_TOOL.value, dict(data))


def test_preferences_do_not_grant_or_check_member_ceiling(app):
    from langbot.pkg.api.application.tool_grants import validate_operation_preferences

    assert validate_operation_preferences(app, context('viewer', PrincipalType.API_KEY), [], ['stats.basic']) == [
        'stats.basic'
    ]
    with pytest.raises(ApplicationAPIException):
        validate_operation_preferences(app, context(), [], ['bot.*'])
    app.persistence_mgr.execute_async.assert_not_awaited()


def test_described_operations_carry_domain_metadata(app):
    setting = installation({'workspace_operations': ['stats.basic'], 'capabilities': ['models.invoke']}, {})
    described = describe_permissions(app, context(), setting)
    operation = next(item for item in described['permissions'] if item['id'] == 'stats.basic')
    capability = next(item for item in described['permissions'] if item['id'] == 'models.invoke')
    assert operation['domain'] == 'stats'
    assert 'domain' not in capability
    assert [domain['domain'] for domain in described['domains']] == ['stats']
    assert described['domains'][0]['label']


@pytest.mark.asyncio
@pytest.mark.parametrize('live', [True, False])
async def test_websocket_proxy_bot_is_authorized_by_live_runtime_not_bots_table(app, monkeypatch, live):
    from langbot.pkg.api.application import plugin_permissions
    from unittest.mock import Mock

    declaration = {'workspace_operations': [], 'capabilities': ['bot.read', 'bot.message.send']}
    monkeypatch.setattr(
        plugin_permissions, 'load_installation', AsyncMock(return_value=installation(declaration, declaration))
    )
    app.persistence_mgr.execute_async = AsyncMock(side_effect=AssertionError('proxy bot has no bots row'))
    app.platform_mgr = SimpleNamespace(has_websocket_proxy_bot=Mock(return_value=live))
    binding = SimpleNamespace(workspace_uuid='workspace', installation_uuid='install')
    for action, data in [
        (PluginToRuntimeAction.GET_BOT_INFO.value, {'bot_uuid': 'websocket-proxy-bot'}),
        (PluginToRuntimeAction.SEND_MESSAGE.value, {'bot_uuid': 'websocket-proxy-bot'}),
        (
            PluginToRuntimeAction.CALL_PLATFORM_API.value,
            {'bot_uuid': 'websocket-proxy-bot', 'action': 'send_message'},
        ),
    ]:
        if live:
            await plugin_permissions.authorize_action(app, binding, action, data)
        else:
            with pytest.raises(ApplicationAPIException) as error:
                await plugin_permissions.authorize_action(app, binding, action, data)
            assert error.value.error.code == 'permission_denied'
    app.platform_mgr.has_websocket_proxy_bot.assert_called_with('workspace')
    app.persistence_mgr.execute_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_websocket_proxy_bot_still_requires_the_send_capability(app, monkeypatch):
    from langbot.pkg.api.application import plugin_permissions

    declaration = {'workspace_operations': [], 'capabilities': []}
    monkeypatch.setattr(
        plugin_permissions, 'load_installation', AsyncMock(return_value=installation(declaration, declaration))
    )
    app.platform_mgr = SimpleNamespace(has_websocket_proxy_bot=lambda workspace_uuid: True)
    binding = SimpleNamespace(workspace_uuid='workspace', installation_uuid='install')
    with pytest.raises(ApplicationAPIException) as error:
        await plugin_permissions.authorize_action(
            app, binding, PluginToRuntimeAction.SEND_MESSAGE.value, {'bot_uuid': 'websocket-proxy-bot'}
        )
    assert error.value.error.details['denied_capabilities'] == ['bot.message.send']


def test_every_capability_is_plugin_native_or_a_workspace_alias():
    from langbot.pkg.api.application.plugin_capabilities import (
        PLUGIN_NATIVE_CAPABILITIES,
        WORKSPACE_ALIAS_CAPABILITIES,
    )

    aliases = set(WORKSPACE_ALIAS_CAPABILITIES)
    assert not PLUGIN_NATIVE_CAPABILITIES & aliases
    assert PLUGIN_NATIVE_CAPABILITIES | aliases == set(CAPABILITY_PERMISSIONS)
    assert LEGACY_CAPABILITIES is COMPATIBILITY_DEFAULT_GRANTS


@pytest.mark.asyncio
async def test_denied_capability_is_named_in_message(app, monkeypatch):
    # Runner failures only surface the message, so it must say what to grant.
    from langbot.pkg.api.application import plugin_permissions

    binding = SimpleNamespace(workspace_uuid='workspace', installation_uuid='install')
    setting = installation({'workspace_operations': [], 'capabilities': ['bot.read']}, {'capabilities': ['bot.read']})
    monkeypatch.setattr(plugin_permissions, 'load_installation', AsyncMock(return_value=setting))
    with pytest.raises(ApplicationAPIException) as error:
        await plugin_permissions.authorize_action(app, binding, PluginToRuntimeAction.INVOKE_LLM.value, {})
    assert error.value.error.code == 'permission_denied'
    assert error.value.error.message.startswith('Plugin capability has not been granted: models.invoke.')
    assert 'Plugin permissions' in error.value.error.message


def test_localagent_parser_permissions_retire_without_new_confirmation(app):
    previous = {
        'workspace_operations': ['bot.list', 'knowledge.parser.list'],
        'capabilities': ['models.invoke', 'knowledge.parser'],
    }
    expected = {'workspace_operations': ['bot.list'], 'capabilities': ['models.invoke']}
    setting = SimpleNamespace(permission_declaration=previous, permission_grants=previous, permission_snapshot=previous)
    assert read_declaration({'spec': {'permissions': previous}}) == expected
    assert effective_grants(app, setting) == expected
    assert not permission_status(app, setting)['pending_confirmation']
    assert 'knowledge.parser' in previous['capabilities']
