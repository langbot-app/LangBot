"""
API integration tests for knowledge base endpoints.

Tests real HTTP API behavior for knowledge base management.

Run: uv run pytest tests/integration/api/test_knowledge.py -q
"""

from __future__ import annotations

import pytest
from unittest.mock import MagicMock, AsyncMock, Mock
from types import SimpleNamespace

from tests.factories import FakeApp


pytestmark = pytest.mark.integration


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
        'langbot.pkg.api.http.controller.groups.knowledge',
        'langbot.pkg.api.http.controller.groups.knowledge.base',
        'langbot.pkg.api.http.controller.groups.knowledge.engines',
        'langbot.pkg.api.http.controller.main',
    ]

    with isolated_sys_modules(
        mocks={
            'langbot.pkg.core.app': mock_app,
            'langbot.pkg.core.entities': mock_entities,
        },
        clear=clear,
    ):
        import langbot.pkg.api.http.controller.groups.knowledge.base as _knowledge  # noqa: E402, F401

        yield


@pytest.fixture(scope='module')
def fake_knowledge_app():
    """Create FakeApp with knowledge services (module scope for reuse)."""
    app = FakeApp()
    app.schedule_service = AsyncMock()

    app.instance_config.data.update(
        {
            'api': {'port': 5300},
            'system': {'allow_modify_login_info': True, 'limitation': {}},
        }
    )

    # Auth services
    app.user_service = Mock()
    app.user_service.is_initialized = AsyncMock(return_value=True)
    app.user_service.verify_jwt_token = AsyncMock(return_value='test@example.com')
    account = SimpleNamespace(
        uuid='00000000-0000-0000-0000-000000000001',
        user='test@example.com',
    )
    app.user_service.get_authenticated_account = AsyncMock(return_value=account)
    app.user_service.get_user_by_email = AsyncMock(return_value=account)
    app.workspace_collaboration_service = SimpleNamespace(
        resolve_account_workspace=AsyncMock(
            return_value=SimpleNamespace(
                execution=SimpleNamespace(
                    instance_uuid='instance-knowledge-api',
                    placement_generation=1,
                ),
                workspace=SimpleNamespace(uuid='00000000-0000-0000-0000-00000000000a'),
                membership=SimpleNamespace(
                    uuid='00000000-0000-0000-0000-000000000010',
                    role='owner',
                    projection_revision=0,
                ),
            )
        )
    )
    app.apikey_service = Mock()
    app.apikey_service.verify_api_key = AsyncMock(return_value=True)

    # Knowledge service
    app.knowledge_service = Mock()
    app.knowledge_service.get_knowledge_bases = AsyncMock(
        return_value=[
            {
                'uuid': 'test-kb-uuid',
                'name': 'Test Knowledge Base',
                'description': 'Test KB description',
                'engine_plugin_id': 'test/engine',
                'created_at': '2024-01-01T00:00:00',
                'updated_at': '2024-01-01T00:00:00',
            }
        ]
    )
    app.knowledge_service.get_knowledge_base = AsyncMock(
        return_value={
            'uuid': 'test-kb-uuid',
            'name': 'Test Knowledge Base',
            'description': 'Test KB description',
            'engine_plugin_id': 'test/engine',
        }
    )
    app.knowledge_service.create_knowledge_base = AsyncMock(return_value='new-kb-uuid')
    app.knowledge_service.update_knowledge_base = AsyncMock(return_value={})
    app.knowledge_service.delete_knowledge_base = AsyncMock()
    app.knowledge_service.get_files_by_knowledge_base = AsyncMock(
        return_value=[{'uuid': 'test-file-uuid', 'filename': 'test.pdf'}]
    )
    app.knowledge_service.store_file_with_identity = AsyncMock(return_value=(17, 'test-file-uuid'))
    app.knowledge_service.delete_file = AsyncMock()
    app.knowledge_service.retrieve_knowledge_base = AsyncMock(return_value=[{'content': 'test result', 'score': 0.95}])

    # RAG manager
    app.rag_mgr = Mock()

    return app


@pytest.fixture(autouse=True)
def reset_service_calls(fake_knowledge_app):
    fake_knowledge_app.knowledge_service.reset_mock()


@pytest.fixture(scope='module')
async def quart_test_client(fake_knowledge_app, http_controller_cls):
    """Create Quart test client (module scope to avoid route re-registration)."""
    controller = http_controller_cls(fake_knowledge_app)
    await controller.initialize()

    client = controller.quart_app.test_client()
    yield client


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestKnowledgeBaseEndpoints:
    """Tests for /api/v1/knowledge/bases endpoints."""

    @pytest.mark.asyncio
    async def test_get_knowledge_bases_success(self, quart_test_client, fake_knowledge_app):
        """GET /api/v1/knowledge/bases returns knowledge base list."""
        response = await quart_test_client.get(
            '/api/v1/knowledge/bases', headers={'Authorization': 'Bearer test_token'}
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'data' in data
        assert 'bases' in data['data']

        called = fake_knowledge_app.knowledge_service.get_knowledge_bases
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == '00000000-0000-0000-0000-00000000000a'
        assert called.await_args.args[1:] == ()
        assert called.await_args.kwargs == {'include_secret': True}
        assert data['data']['bases'] == [
            {
                'uuid': 'test-kb-uuid',
                'name': 'Test Knowledge Base',
                'description': 'Test KB description',
                'engine_plugin_id': 'test/engine',
                'created_at': '2024-01-01T00:00:00',
                'updated_at': '2024-01-01T00:00:00',
            }
        ]

    @pytest.mark.asyncio
    async def test_create_knowledge_base_success(self, quart_test_client, fake_knowledge_app):
        """POST /api/v1/knowledge/bases creates new knowledge base."""
        response = await quart_test_client.post(
            '/api/v1/knowledge/bases',
            headers={'Authorization': 'Bearer test_token'},
            json={'name': 'New KB', 'engine_plugin_id': 'test/engine'},
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'uuid' in data['data']

        called = fake_knowledge_app.knowledge_service.create_knowledge_base
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == '00000000-0000-0000-0000-00000000000a'
        assert called.await_args.args[1:] == ({'name': 'New KB', 'engine_plugin_id': 'test/engine'},)
        assert called.await_args.kwargs == {}
        assert data['data'] == {'uuid': 'new-kb-uuid'}

    @pytest.mark.asyncio
    async def test_get_single_knowledge_base_success(self, quart_test_client, fake_knowledge_app):
        """GET /api/v1/knowledge/bases/{uuid} returns knowledge base."""
        response = await quart_test_client.get(
            '/api/v1/knowledge/bases/test-kb-uuid', headers={'Authorization': 'Bearer test_token'}
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'base' in data['data']

        called = fake_knowledge_app.knowledge_service.get_knowledge_base
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == '00000000-0000-0000-0000-00000000000a'
        assert called.await_args.args[1:] == ('test-kb-uuid',)
        assert called.await_args.kwargs == {'include_secret': True}
        assert data['data']['base'] == {
            'uuid': 'test-kb-uuid',
            'name': 'Test Knowledge Base',
            'description': 'Test KB description',
            'engine_plugin_id': 'test/engine',
        }

    @pytest.mark.asyncio
    async def test_update_knowledge_base_success(self, quart_test_client, fake_knowledge_app):
        """PUT /api/v1/knowledge/bases/{uuid} updates knowledge base."""
        response = await quart_test_client.put(
            '/api/v1/knowledge/bases/test-kb-uuid',
            headers={'Authorization': 'Bearer test_token'},
            json={'name': 'Updated KB'},
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0

        called = fake_knowledge_app.knowledge_service.update_knowledge_base
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == '00000000-0000-0000-0000-00000000000a'
        assert called.await_args.args[1:] == ('test-kb-uuid', {'name': 'Updated KB'})
        assert called.await_args.kwargs == {}

    @pytest.mark.asyncio
    async def test_delete_knowledge_base_success(self, quart_test_client, fake_knowledge_app):
        """DELETE /api/v1/knowledge/bases/{uuid} deletes knowledge base."""
        response = await quart_test_client.delete(
            '/api/v1/knowledge/bases/test-kb-uuid', headers={'Authorization': 'Bearer test_token'}
        )

        assert response.status_code == 200

        called = fake_knowledge_app.knowledge_service.delete_knowledge_base
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == '00000000-0000-0000-0000-00000000000a'
        assert called.await_args.args[1:] == ('test-kb-uuid',)
        assert called.await_args.kwargs == {}
        assert (await response.get_json())['code'] == 0


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestKnowledgeBaseFilesEndpoints:
    """Tests for knowledge base files endpoints."""

    @pytest.mark.asyncio
    async def test_get_files_success(self, quart_test_client, fake_knowledge_app):
        """GET /api/v1/knowledge/bases/{uuid}/files returns files."""
        response = await quart_test_client.get(
            '/api/v1/knowledge/bases/test-kb-uuid/files', headers={'Authorization': 'Bearer test_token'}
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'files' in data['data']

        called = fake_knowledge_app.knowledge_service.get_files_by_knowledge_base
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == '00000000-0000-0000-0000-00000000000a'
        assert called.await_args.args[1:] == ('test-kb-uuid',)
        assert called.await_args.kwargs == {}
        assert data['data']['files'] == [{'uuid': 'test-file-uuid', 'filename': 'test.pdf'}]

    @pytest.mark.asyncio
    @pytest.mark.parametrize('convert', [None, False, True])
    async def test_add_file_to_knowledge_base(self, quart_test_client, fake_knowledge_app, convert):
        """POST /api/v1/knowledge/bases/{uuid}/files adds file."""
        fake_knowledge_app.knowledge_service.store_file_with_identity.reset_mock()
        payload = {'file_id': 'test-file-id', 'parser_plugin_id': 'langbot-team/GeneralParsers'}
        if convert is not None:
            payload['convert_to_markdown'] = convert
        response = await quart_test_client.post(
            '/api/v1/knowledge/bases/test-kb-uuid/files',
            headers={'Authorization': 'Bearer test_token'},
            json=payload,
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'task_id' in data['data']

        called = fake_knowledge_app.knowledge_service.store_file_with_identity
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == '00000000-0000-0000-0000-00000000000a'
        assert called.await_args.args[1:] == ('test-kb-uuid', 'test-file-id')
        assert called.await_args.kwargs == {'convert_to_markdown': convert is not False}
        assert data['data'] == {'task_id': 17, 'file_uuid': 'test-file-uuid'}

    @pytest.mark.asyncio
    async def test_upload_errors_preserve_public_reasons_only(self, quart_test_client, fake_knowledge_app, monkeypatch):
        from zipfile import BadZipFile

        from langbot.pkg.rag.errors import KnowledgeUploadUnavailable
        from langbot.pkg.rag.knowledge.vector_index import VectorIndexConflict
        from langbot.pkg.storage.artifacts import ArtifactError

        store = AsyncMock()
        monkeypatch.setattr(fake_knowledge_app.knowledge_service, 'store_file_with_identity', store)
        for error, status, code, message in (
            (KnowledgeUploadUnavailable('Check the engine'), 409, 'knowledge_upload_unavailable', 'Check the engine'),
            (VectorIndexConflict('Index is changing'), 409, 'knowledge_vector_index_conflict', 'Index is changing'),
            (
                ArtifactError('artifact_expired', 'Artifact has expired', 410),
                410,
                'artifact_expired',
                'Artifact has expired',
            ),
            (
                BadZipFile('private path'),
                400,
                'invalid_input',
                'Cannot read this ZIP file. Recreate the archive and try again.',
            ),
            (ValueError('private path'), 400, 'invalid_input', 'Invalid or unsupported document upload.'),
            (RuntimeError('private path'), 500, 'internal_error', 'Internal server error'),
        ):
            store.side_effect = error
            response = await quart_test_client.post(
                '/api/v1/knowledge/bases/test-kb-uuid/files',
                headers={'Authorization': 'Bearer test_token'},
                json={'file_id': 'test-file-id'},
            )
            assert response.status_code == status
            data = await response.get_json()
            assert data['code'] == code
            assert data['msg'] == message
            if status == 500:
                assert data['request_id'] == response.headers['X-Request-Id']
                assert 'private path' not in str(data)

    @pytest.mark.asyncio
    async def test_delete_file_from_knowledge_base(self, quart_test_client, fake_knowledge_app):
        """DELETE /api/v1/knowledge/bases/{uuid}/files/{file_id}."""
        response = await quart_test_client.delete(
            '/api/v1/knowledge/bases/test-kb-uuid/files/test-file-uuid', headers={'Authorization': 'Bearer test_token'}
        )

        assert response.status_code == 200

        called = fake_knowledge_app.knowledge_service.delete_file
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == '00000000-0000-0000-0000-00000000000a'
        assert called.await_args.args[1:] == ('test-kb-uuid', 'test-file-uuid')
        assert called.await_args.kwargs == {}
        assert (await response.get_json())['code'] == 0


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestKnowledgeBaseRetrieveEndpoint:
    """Tests for knowledge base retrieval endpoint."""

    @pytest.mark.asyncio
    async def test_retrieve_knowledge_success(self, quart_test_client, fake_knowledge_app):
        """POST /api/v1/knowledge/bases/{uuid}/retrieve."""
        response = await quart_test_client.post(
            '/api/v1/knowledge/bases/test-kb-uuid/retrieve',
            headers={'Authorization': 'Bearer test_token'},
            json={'query': 'test query', 'retrieval_settings': {'top_k': 5}},
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'results' in data['data']

        called = fake_knowledge_app.knowledge_service.retrieve_knowledge_base
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == '00000000-0000-0000-0000-00000000000a'
        assert called.await_args.args[1:] == ('test-kb-uuid', 'test query', {'top_k': 5})
        assert called.await_args.kwargs == {}
        assert data['data']['results'] == [{'content': 'test result', 'score': 0.95}]

    @pytest.mark.asyncio
    async def test_retrieve_without_query_returns_error(self, quart_test_client):
        """POST retrieve without query returns 400."""
        response = await quart_test_client.post(
            '/api/v1/knowledge/bases/test-kb-uuid/retrieve', headers={'Authorization': 'Bearer test_token'}, json={}
        )

        assert response.status_code == 400
        data = await response.get_json()
        assert data['code'] == -1


@pytest.mark.asyncio
async def test_legacy_upload_preflight_and_strict_conversion_flag(quart_test_client, fake_knowledge_app):
    headers = {'Authorization': 'Bearer test_token'}
    url = '/api/v1/knowledge/parsers?mime_type=application/pdf'
    assert (await quart_test_client.get(url)).status_code == 401
    response = await quart_test_client.get(url, headers=headers)
    assert response.status_code == 200
    assert (await response.get_json())['data'] == {'parsers': []}
    store = fake_knowledge_app.knowledge_service.store_file_with_identity
    store.reset_mock()
    response = await quart_test_client.post(
        '/api/v1/knowledge/bases/test-kb-uuid/files',
        headers=headers,
        json={'file_id': 'file', 'convert_to_markdown': 'false'},
    )
    assert response.status_code == 400
    store.assert_not_awaited()
