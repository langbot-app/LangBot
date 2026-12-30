"""
API integration tests for pipeline endpoints.

Tests real HTTP API behavior using Quart test client with mocked services.
Extends test_smoke.py coverage for pipeline-related endpoints.

Run: uv run pytest tests/integration/api/test_pipelines.py -q
"""

from __future__ import annotations

import json
import uuid
import pytest
from unittest.mock import MagicMock, AsyncMock, Mock
from types import SimpleNamespace

from tests.factories import FakeApp
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


pytestmark = pytest.mark.integration


# ============== FIXTURE FOR SYS.MODULES ISOLATION ==============


@pytest.fixture(scope='module')
def mock_circular_import_chain():
    """Break circular import chain for API controller."""
    from tests.utils.import_isolation import isolated_sys_modules, MockLifecycleControlScope

    class FakeMinimalApplication:
        pass

    mock_app = MagicMock()
    mock_app.Application = FakeMinimalApplication

    mock_entities = MagicMock()
    mock_entities.LifecycleControlScope = MockLifecycleControlScope

    clear = [
        'langbot.pkg.api.http.controller.group',
        'langbot.pkg.api.http.controller.groups',
        'langbot.pkg.api.http.controller.groups.pipelines',
        'langbot.pkg.api.http.controller.groups.pipelines.pipelines',
        'langbot.pkg.api.http.controller.groups.pipelines.embed',
        'langbot.pkg.api.http.controller.groups.pipelines.websocket_chat',
        'langbot.pkg.api.http.controller.main',
    ]

    with isolated_sys_modules(
        mocks={
            'langbot.pkg.core.app': mock_app,
            'langbot.pkg.core.entities': mock_entities,
        },
        clear=clear,
    ):
        # Import groups after mocking to populate preregistered_groups
        import langbot.pkg.api.http.controller.groups.pipelines.pipelines as _pipelines  # noqa: E402, F401
        import langbot.pkg.api.http.controller.groups.pipelines.websocket_chat as _websocket_chat  # noqa: E402, F401

        yield


# ============== FAKE APPLICATION WITH PIPELINE SERVICES ==============


@pytest.fixture(scope='module')
def fake_pipeline_app():
    """Create FakeApp with pipeline-specific services (module scope for reuse)."""
    app = FakeApp()
    app.schedule_service = AsyncMock()

    # Pipeline config
    app.instance_config.data.update(
        {
            'api': {'port': 5300},
            'system': {'allow_modify_login_info': True, 'limitation': {}},
        }
    )

    # Auth services
    account = SimpleNamespace(uuid='account-test', user='test@example.com')
    app.user_service = Mock()
    app.user_service.is_initialized = AsyncMock(return_value=True)
    app.user_service.verify_jwt_token = AsyncMock(return_value='test@example.com')
    app.user_service.get_user_by_email = AsyncMock(return_value=account)
    app.user_service.get_authenticated_account = AsyncMock(return_value=account)
    app.workspace_collaboration_service = SimpleNamespace(
        resolve_account_workspace=AsyncMock(
            return_value=SimpleNamespace(
                workspace=SimpleNamespace(uuid='workspace-test'),
                membership=SimpleNamespace(
                    uuid='membership-test',
                    role='owner',
                    projection_revision=0,
                ),
                execution=SimpleNamespace(instance_uuid='instance-test', placement_generation=1),
            )
        )
    )
    app.apikey_service = Mock()
    app.apikey_service.verify_api_key = AsyncMock(return_value=True)

    # Pipeline service
    app.pipeline_service = Mock()
    app.pipeline_service.get_pipeline_metadata = AsyncMock(
        return_value=[
            {'name': 'trigger', 'stages': []},
            {'name': 'ai', 'stages': []},
        ]
    )
    app.pipeline_service.get_pipelines = AsyncMock(
        return_value=[
            {
                'uuid': 'test-pipeline-uuid',
                'name': 'Test Pipeline',
                'description': 'Test description',
                'created_at': '2024-01-01T00:00:00',
                'updated_at': '2024-01-01T00:00:00',
                'is_default': False,
            }
        ]
    )
    app.pipeline_service.get_pipeline = AsyncMock(
        return_value={
            'uuid': 'test-pipeline-uuid',
            'name': 'Test Pipeline',
            'config': {},
        }
    )
    app.pipeline_service.create_pipeline = AsyncMock(return_value='new-pipeline-uuid')
    app.pipeline_service.update_pipeline = AsyncMock(return_value={})
    app.pipeline_service.delete_pipeline = AsyncMock()
    app.pipeline_service.copy_pipeline_result = AsyncMock(
        return_value={'uuid': 'copied-pipeline-uuid', 'ignored_keys': ['trigger']}
    )

    # Bot service
    app.bot_service = Mock()
    app.bot_service.get_bots = AsyncMock(return_value=[])
    app.bot_service.create_bot = AsyncMock(return_value={'uuid': 'new-bot-uuid'})

    # Workspace-scoped dashboard WebSocket proxy
    app.monitoring_service = SimpleNamespace(reset_debug_chat_context=AsyncMock())
    websocket_adapter = Mock()
    websocket_adapter.get_websocket_messages = Mock(return_value=[])
    websocket_adapter.reset_session = Mock()
    websocket_adapter.handle_websocket_message = AsyncMock()
    websocket_proxy_bot = Mock(adapter=websocket_adapter)
    app.platform_mgr = Mock()
    app.platform_mgr.get_websocket_proxy_bot = AsyncMock(return_value=websocket_proxy_bot)

    # MCP service (for extensions endpoint)
    app.mcp_service = Mock()
    app.mcp_service.get_mcp_servers = AsyncMock(return_value=[])

    # Skill service (for extensions endpoint)
    app.skill_service = Mock()
    app.skill_service.list_skills = AsyncMock(return_value=[])

    # Plugin connector (for extensions endpoint)
    app.plugin_connector.list_plugins = AsyncMock(return_value=[])

    # The extensions endpoint delegates to the real service, which reads the
    # pipeline through the mocked ``get_pipeline`` and finds no plugin grants.
    from langbot.pkg.api.http.service.pipeline import PipelineService

    app.persistence_mgr.execute_async = AsyncMock(return_value=[])
    extensions_service = PipelineService(app)
    extensions_service.get_pipeline = app.pipeline_service.get_pipeline
    app.pipeline_service.get_pipeline_extensions = extensions_service.get_pipeline_extensions

    return app


@pytest.fixture(autouse=True)
def reset_service_calls(fake_pipeline_app):
    fake_pipeline_app.pipeline_service.reset_mock()
    fake_pipeline_app.monitoring_service.reset_debug_chat_context.reset_mock()


@pytest.fixture(scope='module')
async def quart_test_client(fake_pipeline_app, http_controller_cls):
    """Create Quart test client (module scope to avoid route re-registration)."""
    controller = http_controller_cls(fake_pipeline_app)
    await controller.initialize()

    client = controller.quart_app.test_client()
    yield client


# ============== PIPELINE ENDPOINT TESTS ==============


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestPipelineMetadataEndpoint:
    """Tests for /api/v1/pipelines/_/metadata endpoint."""

    @pytest.mark.asyncio
    async def test_get_pipeline_metadata_success(self, quart_test_client, fake_pipeline_app):
        """GET /api/v1/pipelines/_/metadata returns metadata list."""
        response = await quart_test_client.get(
            '/api/v1/pipelines/_/metadata', headers={'Authorization': 'Bearer test_token'}
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'data' in data
        assert isinstance(data['data'], dict)

        called = fake_pipeline_app.pipeline_service.get_pipeline_metadata
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == 'workspace-test'
        assert called.await_args.args[1:] == ()
        assert called.await_args.kwargs == {}
        assert data['data'] == {'configs': [{'name': 'trigger', 'stages': []}, {'name': 'ai', 'stages': []}]}

    @pytest.mark.asyncio
    async def test_get_pipeline_metadata_requires_auth(self, quart_test_client):
        """Pipeline metadata endpoint requires authentication."""
        response = await quart_test_client.get('/api/v1/pipelines/_/metadata')
        assert response.status_code == 401


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestPipelinesListEndpoint:
    """Tests for /api/v1/pipelines endpoint."""

    @pytest.mark.asyncio
    async def test_get_pipelines_success(self, quart_test_client, fake_pipeline_app):
        """GET /api/v1/pipelines returns pipeline list."""
        response = await quart_test_client.get('/api/v1/pipelines', headers={'Authorization': 'Bearer test_token'})

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'data' in data

        called = fake_pipeline_app.pipeline_service.get_pipelines
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == 'workspace-test'
        assert called.await_args.args[1:] == ('created_at', 'DESC')
        assert called.await_args.kwargs == {'include_secret': True}
        assert data['data']['pipelines'] == [
            {
                'uuid': 'test-pipeline-uuid',
                'name': 'Test Pipeline',
                'description': 'Test description',
                'created_at': '2024-01-01T00:00:00',
                'updated_at': '2024-01-01T00:00:00',
                'is_default': False,
            }
        ]

    @pytest.mark.asyncio
    async def test_get_pipelines_with_sort_param(self, quart_test_client, fake_pipeline_app):
        """GET pipelines with sort parameter."""
        response = await quart_test_client.get(
            '/api/v1/pipelines?sort_by=name&sort_order=ASC', headers={'Authorization': 'Bearer test_token'}
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0

        called = fake_pipeline_app.pipeline_service.get_pipelines
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == 'workspace-test'
        assert called.await_args.args[1:] == ('name', 'ASC')
        assert called.await_args.kwargs == {'include_secret': True}


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestPipelinesCRUDEndpoints:
    """Tests for pipeline CRUD operations."""

    @pytest.mark.asyncio
    async def test_get_single_pipeline_success(self, quart_test_client, fake_pipeline_app):
        """GET /api/v1/pipelines/{uuid} returns pipeline."""
        response = await quart_test_client.get(
            '/api/v1/pipelines/test-pipeline-uuid', headers={'Authorization': 'Bearer test_token'}
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'data' in data

        called = fake_pipeline_app.pipeline_service.get_pipeline
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == 'workspace-test'
        assert called.await_args.args[1:] == ('test-pipeline-uuid',)
        assert called.await_args.kwargs == {'include_secret': True}
        assert data['data']['pipeline'] == {'uuid': 'test-pipeline-uuid', 'name': 'Test Pipeline', 'config': {}}

    @pytest.mark.asyncio
    async def test_create_pipeline_success(self, quart_test_client, fake_pipeline_app):
        """POST /api/v1/pipelines creates new pipeline."""
        response = await quart_test_client.post(
            '/api/v1/pipelines',
            headers={'Authorization': 'Bearer test_token'},
            json={
                'name': 'New Pipeline',
                'config': {'trigger': {}, 'output': {'misc': {'at-sender': True, 'remove-think': False}}},
            },
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'uuid' in data['data']

        called = fake_pipeline_app.pipeline_service.create_pipeline
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == 'workspace-test'
        assert called.await_args.args[1]['name'] == 'New Pipeline'
        assert called.await_args.kwargs == {'default': False}
        assert data['data'] == {'uuid': 'new-pipeline-uuid', 'ignored_keys': ['output.misc.at-sender', 'trigger']}

    @pytest.mark.asyncio
    async def test_create_default_pipeline_forwards_default_flag(self, quart_test_client, fake_pipeline_app):
        """POST /api/v1/pipelines explicitly creates a default pipeline."""
        fake_pipeline_app.pipeline_service.create_pipeline.reset_mock()

        response = await quart_test_client.post(
            '/api/v1/pipelines',
            headers={'Authorization': 'Bearer test_token'},
            json={'name': 'Default Pipeline', 'config': {}, 'is_default': True},
        )

        assert response.status_code == 200
        call = fake_pipeline_app.pipeline_service.create_pipeline.await_args
        assert call.kwargs == {'default': True}
        assert call.args[1]['is_default'] is True

    @pytest.mark.asyncio
    async def test_update_pipeline_success(self, quart_test_client, fake_pipeline_app):
        """PUT /api/v1/pipelines/{uuid} updates pipeline."""
        response = await quart_test_client.put(
            '/api/v1/pipelines/test-pipeline-uuid',
            headers={'Authorization': 'Bearer test_token'},
            json={'name': 'Updated Pipeline'},
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0

        called = fake_pipeline_app.pipeline_service.update_pipeline
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == 'workspace-test'
        assert called.await_args.args[1:] == ('test-pipeline-uuid', {'name': 'Updated Pipeline'})
        assert called.await_args.kwargs == {}

    @pytest.mark.asyncio
    async def test_delete_pipeline_success(self, quart_test_client, fake_pipeline_app):
        """DELETE /api/v1/pipelines/{uuid} deletes pipeline."""
        response = await quart_test_client.delete(
            '/api/v1/pipelines/test-pipeline-uuid', headers={'Authorization': 'Bearer test_token'}
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0

        called = fake_pipeline_app.pipeline_service.delete_pipeline
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == 'workspace-test'
        assert called.await_args.args[1:] == ('test-pipeline-uuid',)
        assert called.await_args.kwargs == {}

    @pytest.mark.asyncio
    async def test_copy_pipeline_success(self, quart_test_client, fake_pipeline_app):
        """POST /api/v1/pipelines/{uuid}/copy copies pipeline."""
        response = await quart_test_client.post(
            '/api/v1/pipelines/test-pipeline-uuid/copy', headers={'Authorization': 'Bearer test_token'}
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'uuid' in data['data']

        called = fake_pipeline_app.pipeline_service.copy_pipeline_result
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == 'workspace-test'
        assert called.await_args.args[1:] == ('test-pipeline-uuid',)
        assert called.await_args.kwargs == {}
        assert data['data'] == {'uuid': 'copied-pipeline-uuid', 'ignored_keys': ['trigger']}


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestPipelineExtensionsEndpoint:
    """Tests for pipeline extensions."""

    @pytest.mark.asyncio
    async def test_get_extensions(self, quart_test_client, fake_pipeline_app):
        """GET /api/v1/pipelines/{uuid}/extensions."""
        fake_pipeline_app.plugin_connector.list_plugins.return_value = [{'name': 'extension-plugin'}]
        fake_pipeline_app.mcp_service.get_mcp_servers.return_value = [{'uuid': 'extension-mcp'}]
        fake_pipeline_app.skill_service.list_skills.return_value = [{'name': 'extension-skill'}]
        response = await quart_test_client.get(
            '/api/v1/pipelines/test-pipeline-uuid/extensions', headers={'Authorization': 'Bearer test_token'}
        )

        # Should return 200 if pipeline found
        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0

        called = fake_pipeline_app.pipeline_service.get_pipeline
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == 'workspace-test'
        assert called.await_args.args[1:] == ('test-pipeline-uuid',)
        assert called.await_args.kwargs == {}
        assert data['data']['available_plugins'] == [{'name': 'extension-plugin'}]
        assert data['data']['available_mcp_servers'] == [{'uuid': 'extension-mcp'}]
        assert data['data']['available_skills'] == [{'name': 'extension-skill'}]
        assert data['data']['bound_plugins'] == []
        assert data['data']['bound_mcp_servers'] == []
        assert data['data']['bound_skills'] == []
        assert data['data']['enable_all_plugins'] is False
        assert data['data']['enable_all_mcp_servers'] is False
        assert data['data']['enable_all_skills'] is False

    @pytest.mark.asyncio
    async def test_get_extensions_redacts_available_plugin_secrets(
        self,
        quart_test_client,
        fake_pipeline_app,
    ):
        connector = fake_pipeline_app.plugin_connector
        raw_plugin = {
            'plugin_config': {'apiKey': 'plugin-secret'},
            'debug': {'plugin_debug_key': 'debug-secret'},
        }
        connector.list_plugins.return_value = [raw_plugin]
        try:
            response = await quart_test_client.get(
                '/api/v1/pipelines/test-pipeline-uuid/extensions',
                headers={'Authorization': 'Bearer test_token'},
            )
        finally:
            connector.list_plugins.return_value = []

        assert response.status_code == 200
        plugin = (await response.get_json())['data']['available_plugins'][0]
        assert plugin['plugin_config']['apiKey'] == '***'
        assert plugin['debug']['plugin_debug_key'] == '***'
        assert raw_plugin['plugin_config']['apiKey'] == 'plugin-secret'

    @pytest.mark.asyncio
    async def test_get_extensions_hides_connector_bound_to_another_workspace(
        self,
        quart_test_client,
        fake_pipeline_app,
    ):
        connector = fake_pipeline_app.plugin_connector
        original_enabled = connector.is_enable_plugin
        connector.is_enable_plugin = True
        connector.require_workspace_context.reset_mock()
        connector.list_plugins.reset_mock()
        connector.require_workspace_context.side_effect = WorkspaceNotFoundError('Plugin resource not found')
        try:
            response = await quart_test_client.get(
                '/api/v1/pipelines/test-pipeline-uuid/extensions',
                headers={'Authorization': 'Bearer test_token'},
            )
        finally:
            connector.require_workspace_context.side_effect = None
            connector.is_enable_plugin = original_enabled

        assert response.status_code == 404
        connector.list_plugins.assert_not_awaited()


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestPipelineDashboardWebSocket:
    @pytest.mark.asyncio
    async def test_websocket_authenticates_before_registering(self, quart_test_client, fake_pipeline_app, monkeypatch):
        import langbot.pkg.api.http.controller.groups.pipelines.websocket_chat as chat

        authenticated = False
        original_authenticate = chat.WebSocketChatRouterGroup._authenticate_websocket
        original_add = chat.ws_connection_manager.add_connection
        proxy = fake_pipeline_app.platform_mgr.get_websocket_proxy_bot

        async def authenticate(router):
            nonlocal authenticated
            result = await original_authenticate(router)
            authenticated = True
            return result

        async def get_proxy(*_args, **_kwargs):
            assert authenticated, 'Runtime lookup must follow authentication'
            return proxy.return_value

        async def add_connection(*args, **kwargs):
            assert authenticated, 'Connection registration must follow authentication'
            return await original_add(*args, **kwargs)

        monkeypatch.setattr(chat.WebSocketChatRouterGroup, '_authenticate_websocket', authenticate)
        monkeypatch.setattr(proxy, 'side_effect', get_proxy)
        monkeypatch.setattr(chat.ws_connection_manager, 'add_connection', add_connection)
        async with quart_test_client.websocket(
            '/api/v1/pipelines/test-pipeline-uuid/ws/connect?session_type=person',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            await websocket.send(
                json.dumps(
                    {
                        'type': 'authenticate',
                        'token': 'test_token',
                        'workspace_uuid': 'workspace-test',
                    }
                )
            )
            connected = json.loads(await websocket.receive())
            assert connected['type'] == 'connected'
            assert connected['pipeline_uuid'] == 'test-pipeline-uuid'
            await websocket.send(json.dumps({'type': 'disconnect'}))

        fake_pipeline_app.workspace_collaboration_service.resolve_account_workspace.assert_awaited_with(
            'account-test',
            'workspace-test',
        )
        fake_pipeline_app.platform_mgr.get_websocket_proxy_bot.assert_awaited()

    @pytest.mark.asyncio
    async def test_websocket_rejects_non_auth_first_frame(self, quart_test_client, fake_pipeline_app, monkeypatch):
        import langbot.pkg.api.http.controller.groups.pipelines.websocket_chat as chat

        proxy = fake_pipeline_app.platform_mgr.get_websocket_proxy_bot
        proxy.reset_mock()
        add_connection = AsyncMock(wraps=chat.ws_connection_manager.add_connection)
        monkeypatch.setattr(chat.ws_connection_manager, 'add_connection', add_connection)
        async with quart_test_client.websocket(
            '/api/v1/pipelines/test-pipeline-uuid/ws/connect?session_type=person',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            await websocket.send(json.dumps({'type': 'message', 'message': []}))
            response = json.loads(await websocket.receive())
            assert response == {'type': 'error', 'message': 'Unauthorized'}

        proxy.assert_not_awaited()
        add_connection.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_websocket_rechecks_revocable_membership_before_each_message(
        self,
        quart_test_client,
        fake_pipeline_app,
    ):
        access = fake_pipeline_app.workspace_collaboration_service.resolve_account_workspace.return_value
        adapter = fake_pipeline_app.platform_mgr.get_websocket_proxy_bot.return_value.adapter
        original_role = access.membership.role
        adapter.handle_websocket_message.reset_mock()
        try:
            async with quart_test_client.websocket(
                '/api/v1/pipelines/test-pipeline-uuid/ws/connect?session_type=person',
                headers={'Origin': 'http://localhost'},
            ) as websocket:
                await websocket.send(
                    json.dumps(
                        {
                            'type': 'authenticate',
                            'token': 'test_token',
                            'workspace_uuid': 'workspace-test',
                        }
                    )
                )
                assert json.loads(await websocket.receive())['type'] == 'connected'

                access.membership.role = 'viewer'
                await websocket.send(json.dumps({'type': 'message', 'message': []}))
                assert json.loads(await websocket.receive()) == {
                    'type': 'error',
                    'message': 'Unauthorized',
                }
        finally:
            access.membership.role = original_role

        adapter.handle_websocket_message.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('query', 'expected_session_id'),
        [
            (
                '&session_id=2f6c1e5a-7b3d-4c8e-9a1f-0d2e3c4b5a69',
                f'debug-{uuid.uuid5(uuid.NAMESPACE_OID, "account-test:2f6c1e5a-7b3d-4c8e-9a1f-0d2e3c4b5a69")}',
            ),
            ('', None),
        ],
        ids=['own-dialog-conversation', 'legacy-shared-conversation'],
    )
    async def test_websocket_registers_the_dialog_conversation(
        self,
        quart_test_client,
        fake_pipeline_app,
        monkeypatch,
        query,
        expected_session_id,
    ):
        import langbot.pkg.api.http.controller.groups.pipelines.websocket_chat as chat

        add_connection = AsyncMock(wraps=chat.ws_connection_manager.add_connection)
        monkeypatch.setattr(chat.ws_connection_manager, 'add_connection', add_connection)
        async with quart_test_client.websocket(
            f'/api/v1/pipelines/test-pipeline-uuid/ws/connect?session_type=person{query}',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            await websocket.send(
                json.dumps({'type': 'authenticate', 'token': 'test_token', 'workspace_uuid': 'workspace-test'})
            )
            assert json.loads(await websocket.receive())['type'] == 'connected'
            await websocket.send(json.dumps({'type': 'disconnect'}))

        assert add_connection.await_args.kwargs['session_id'] == expected_session_id

    @pytest.mark.asyncio
    async def test_websocket_rejects_malformed_dialog_conversation(
        self,
        quart_test_client,
        fake_pipeline_app,
        monkeypatch,
    ):
        import langbot.pkg.api.http.controller.groups.pipelines.websocket_chat as chat

        add_connection = AsyncMock(wraps=chat.ws_connection_manager.add_connection)
        monkeypatch.setattr(chat.ws_connection_manager, 'add_connection', add_connection)
        async with quart_test_client.websocket(
            '/api/v1/pipelines/test-pipeline-uuid/ws/connect?session_type=person&session_id=other-dialog',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            await websocket.send(
                json.dumps({'type': 'authenticate', 'token': 'test_token', 'workspace_uuid': 'workspace-test'})
            )
            assert json.loads(await websocket.receive()) == {'type': 'error', 'message': 'session_id must be a UUID4'}

        add_connection.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('method', 'path', 'adapter_method'),
        [('get', 'messages', 'get_websocket_messages'), ('post', 'reset', 'reset_session')],
    )
    async def test_dashboard_history_and_reset_use_the_dialog_conversation(
        self,
        quart_test_client,
        fake_pipeline_app,
        method,
        path,
        adapter_method,
    ):
        adapter = fake_pipeline_app.platform_mgr.get_websocket_proxy_bot.return_value.adapter
        headers = {'Authorization': 'Bearer test_token', 'X-Workspace-Id': 'workspace-test'}
        url = f'/api/v1/pipelines/test-pipeline-uuid/ws/{path}/person'
        session_id = '2f6c1e5a-7b3d-4c8e-9a1f-0d2e3c4b5a69'
        request = getattr(quart_test_client, method)

        getattr(adapter, adapter_method).reset_mock()
        assert (await request(f'{url}?session_id={session_id}', headers=headers)).status_code == 200
        assert (await request(url, headers=headers)).status_code == 200
        assert (await request(f'{url}?session_id=not-a-uuid', headers=headers)).status_code == 400

        assert [call.args for call in getattr(adapter, adapter_method).call_args_list] == [
            ('test-pipeline-uuid', 'person', f'debug-{uuid.uuid5(uuid.NAMESPACE_OID, f"account-test:{session_id}")}'),
            ('test-pipeline-uuid', 'person', None),
        ]
        reset = fake_pipeline_app.monitoring_service.reset_debug_chat_context
        if path == 'reset':
            reset.assert_awaited_once()
            context, pipeline, kind, dialog = reset.await_args.args
            assert context.workspace_uuid == 'workspace-test'
            assert (pipeline, kind, dialog) == adapter.reset_session.call_args_list[0].args
        else:
            reset.assert_not_awaited()

    async def test_busy_debug_reset_keeps_visible_messages(self, quart_test_client, fake_pipeline_app, monkeypatch):
        from langbot.pkg.entity.errors.platform import SessionBusyError

        adapter = fake_pipeline_app.platform_mgr.get_websocket_proxy_bot.return_value.adapter
        adapter.reset_session.reset_mock()
        reset = fake_pipeline_app.monitoring_service.reset_debug_chat_context
        monkeypatch.setattr(reset, 'side_effect', SessionBusyError('busy'))
        response = await quart_test_client.post(
            f'/api/v1/pipelines/test-pipeline-uuid/ws/reset/group?session_id={uuid.uuid4()}',
            headers={'Authorization': 'Bearer test_token', 'X-Workspace-Id': 'workspace-test'},
        )
        assert response.status_code == 409
        assert (await response.get_json())['code'] == 'session_busy'
        adapter.reset_session.assert_not_called()

    async def test_two_open_dialogs_keep_replies_and_history_separate(
        self, quart_test_client, fake_pipeline_app, monkeypatch
    ):
        import asyncio
        import uuid
        from contextlib import AsyncExitStack
        from langbot_plugin.api.entities.builtin.platform import events, message
        from langbot.pkg.platform.adapters.websocket.adapter import WebSocketAdapter

        logger = AsyncMock()
        logger.execution_context = SimpleNamespace(
            instance_uuid='instance-test', workspace_uuid='workspace-test', placement_generation=1
        )
        adapter = WebSocketAdapter.model_construct(ap=Mock(), logger=logger)
        adapter.ap.sess_mgr.session_list = []
        proxy = fake_pipeline_app.platform_mgr.get_websocket_proxy_bot.return_value
        monkeypatch.setattr(proxy, 'adapter', adapter)

        async def echo(event, transport):
            await transport.reply_message(
                event, message.MessageChain([message.Plain(text=f'echo-{event.message_chain}')])
            )

        adapter.register_listener(events.FriendMessage, echo)
        sessions = [str(uuid.uuid4()) for _ in range(2)]
        root = '/api/v1/pipelines/test-pipeline-uuid/ws'
        headers = {'Authorization': 'Bearer test_token', 'X-Workspace-Id': 'workspace-test'}
        async with AsyncExitStack() as stack:
            sockets = []
            for sid in sessions:
                ws = await stack.enter_async_context(
                    quart_test_client.websocket(
                        f'{root}/connect?session_id={sid}', headers={'Origin': 'http://localhost'}
                    )
                )
                await ws.send_json({'type': 'authenticate', 'token': 'test_token', 'workspace_uuid': 'workspace-test'})
                assert (await ws.receive_json())['type'] == 'connected'
                sockets.append(ws)
            await asyncio.gather(
                *(
                    ws.send_json({'type': 'message', 'message': [{'type': 'Plain', 'text': str(i)}]})
                    for i, ws in enumerate(sockets)
                )
            )
            for i, ws in enumerate(sockets):
                async with asyncio.timeout(5):
                    frames = [await ws.receive_json(), await ws.receive_json()]
                assert [f['data']['content'] for f in frames] == [str(i), f'echo-{i}']
                await ws.send_json({'type': 'disconnect'})

        response = await quart_test_client.post(f'{root}/reset/person?session_id={sessions[0]}', headers=headers)
        assert response.status_code == 200
        for sid, expected in zip(sessions, [[], ['1', 'echo-1']], strict=True):
            response = await quart_test_client.get(f'{root}/messages/person?session_id={sid}', headers=headers)
            assert [m['content'] for m in (await response.get_json())['data']['messages']] == expected

    @pytest.mark.asyncio
    async def test_dashboard_history_requires_runtime_permission(self, quart_test_client, fake_pipeline_app):
        access = fake_pipeline_app.workspace_collaboration_service.resolve_account_workspace.return_value
        original_role = access.membership.role
        access.membership.role = 'viewer'
        try:
            response = await quart_test_client.get(
                '/api/v1/pipelines/test-pipeline-uuid/ws/messages/person',
                headers={
                    'Authorization': 'Bearer test_token',
                    'X-Workspace-Id': 'workspace-test',
                },
            )
        finally:
            access.membership.role = original_role

        assert response.status_code == 403
