from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import quart
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.controller.groups.plugins import PluginsRouterGroup
from langbot.pkg.api.http.controller.groups.system import SystemRouterGroup
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.persistence.mgr import PersistenceManager


pytestmark = pytest.mark.asyncio


WORKSPACE = 'workspace-a'


def _request_context(role: str = 'owner') -> RequestContext:
    return RequestContext(
        'instance-a',
        7,
        'request-a',
        'user_token',
        PrincipalContext(PrincipalType.ACCOUNT, account_uuid='account-a'),
        WorkspaceContext(WORKSPACE, 'membership-a', role, frozenset()),
    )


def _access(role: str = 'owner') -> SimpleNamespace:
    return SimpleNamespace(
        workspace=SimpleNamespace(uuid=WORKSPACE),
        membership=SimpleNamespace(uuid='membership-a', role=role, projection_revision=4),
        execution=SimpleNamespace(instance_uuid='instance-a', placement_generation=7),
    )


async def test_stored_plugin_config_reads_workspace_row_and_falls_back(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "plugin-config.db"}')
    async with engine.begin() as connection:
        await connection.run_sync(PluginSetting.__table__.create)
        await connection.execute(
            sa.insert(PluginSetting).values(
                workspace_uuid=WORKSPACE,
                plugin_author='author',
                plugin_name='plugin',
                config={'persisted': True, 'value': 3},
                install_info={'_manifest': {'metadata': {'name': 'plugin'}}},
            )
        )

    persistence_mgr = PersistenceManager(SimpleNamespace())
    persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    router = object.__new__(PluginsRouterGroup)
    connector = AsyncMock()
    connector.get_plugin_info.return_value = {'plugin_config': {'fallback': True}}
    router.ap = SimpleNamespace(persistence_mgr=persistence_mgr, plugin_connector=connector)

    stored, revision, manifest = await router._get_stored_plugin_config(_request_context(), 'author', 'plugin')
    connector.get_plugin_info.assert_not_awaited()
    assert manifest == {'metadata': {'name': 'plugin'}}
    missing, missing_revision, _ = await router._get_stored_plugin_config(
        _request_context(), 'missing-author', 'missing-plugin'
    )
    connector.get_plugin_info.return_value = None
    assert await router._get_stored_plugin_config(_request_context(), 'missing-author', 'missing-plugin') is None

    assert stored == {'persisted': True, 'value': 3}
    assert revision.endswith(':1')
    assert missing_revision is None
    assert missing == {'fallback': True}
    await engine.dispose()


async def _system_client(persistence_mgr, *, role: str = 'owner', mode: str = 'oss'):
    account = SimpleNamespace(uuid='account-a', user='owner@example.com')
    ap = SimpleNamespace(
        persistence_mgr=persistence_mgr,
        user_service=SimpleNamespace(get_authenticated_account=AsyncMock(return_value=account)),
        workspace_collaboration_service=SimpleNamespace(
            resolve_account_workspace=AsyncMock(return_value=_access(role))
        ),
        instance_config=SimpleNamespace(
            data={
                'plugin': {'enable_marketplace': True},
                'space': {},
                'system': {'limitation': {}},
                'mcp': {'stdio': {'enabled': True}},
            }
        ),
        deployment=SimpleNamespace(mode=mode),
        invitation_delivery_service=SimpleNamespace(capability=Mock(return_value={'enabled': False})),
    )
    app = quart.Quart(__name__)
    router = SystemRouterGroup(ap, app)
    await router.initialize()
    return app.test_client(), persistence_mgr


async def test_system_wizard_updates_metadata_and_clears_progress():
    existing = Mock()
    existing.first.return_value = object()
    persistence_mgr = SimpleNamespace(execute_async=AsyncMock(side_effect=[existing, Mock(), Mock()]))
    client, persistence_mgr = await _system_client(persistence_mgr)

    response = await client.post(
        '/api/v1/system/wizard/completed',
        headers={'Authorization': 'Bearer token'},
        json={'status': 'completed'},
    )

    assert response.status_code == 200
    assert (await response.get_json())['data'] == {}
    assert persistence_mgr.execute_async.await_count == 3
    statements = [call.args[0] for call in persistence_mgr.execute_async.await_args_list]
    assert isinstance(statements[0], sa.sql.Select)
    assert isinstance(statements[1], sa.sql.Update)
    assert isinstance(statements[2], sa.sql.Delete)

    response = await client.post(
        '/api/v1/system/wizard/completed',
        headers={'Authorization': 'Bearer token'},
        json={'status': 'invalid'},
    )
    assert response.status_code == 400
    assert persistence_mgr.execute_async.await_count == 3


async def test_system_info_reads_wizard_metadata_inside_cloud_tenant_uow():
    rows = [
        SimpleNamespace(key='wizard_status', value='completed'),
        SimpleNamespace(key='wizard_progress', value='{"step": 2, "bot_saved": true}'),
    ]
    scopes = []

    @asynccontextmanager
    async def tenant_uow(workspace_uuid):
        scopes.append(workspace_uuid)
        yield SimpleNamespace()

    persistence_mgr = SimpleNamespace(
        mode=SimpleNamespace(value='cloud_runtime'),
        tenant_uow=tenant_uow,
        execute_async=AsyncMock(return_value=rows),
    )
    client, _ = await _system_client(persistence_mgr, mode='cloud')

    response = await client.get('/api/v1/system/info', headers={'Authorization': 'Bearer token'})

    assert response.status_code == 200
    data = (await response.get_json())['data']
    assert data['wizard_status'] == 'completed'
    assert data['wizard_progress'] == {'step': 2, 'bot_saved': True}
    assert scopes == [WORKSPACE]
    persistence_mgr.execute_async.assert_awaited_once()
