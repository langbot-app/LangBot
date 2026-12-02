"""Model projections, masked edits and Workspace operation boundaries."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa

from langbot.pkg.api.application import ApplicationAPI, ApplicationAPIException
from langbot.pkg.api.application.service_operations import operations
from langbot.pkg.api.authz import Permission
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.service.model import (
    ASRModelsService,
    EmbeddingModelsService,
    RerankModelsService,
    TTSModelsService,
)
from langbot.pkg.entity.persistence.model import (
    ASRModel,
    EmbeddingModel,
    LLMModel,
    ModelProvider,
    RerankModel,
    TTSModel,
)
from tests.unit_tests.api.http.service.test_tenant_resource_isolation import WORKSPACE_A, WORKSPACE_B

pytest_plugins = ['tests.unit_tests.api.http.service.test_tenant_resource_isolation']
pytestmark = pytest.mark.asyncio


RAW_URL = 'https://user:password@models.invalid:8080/v1?token=first&token=second&region=eu'
MASKED_URL = 'https://***@models.invalid:8080/v1?token=***&token=***&region=eu'
LEGACY_NAME = 'user:password@models.invalid:8080'


async def _seed_legacy_provider(engine):
    async with engine.begin() as conn:
        await conn.execute(
            sa.update(ModelProvider)
            .where(ModelProvider.uuid == 'provider-a')
            .values(name=LEGACY_NAME, base_url=RAW_URL, api_keys=['key-one', 'key-two'])
        )


async def test_model_and_provider_reads_project_the_same_credentials(tenant_services):
    ap, engine = tenant_services
    await _seed_legacy_provider(engine)
    async with engine.begin() as conn:
        await conn.execute(
            sa.insert(LLMModel).values(
                uuid='second-model', workspace_uuid=WORKSPACE_A, provider_uuid='provider-a', name='Second'
            )
        )
    serialize = Mock(wraps=ap.persistence_mgr.serialize_model)
    ap.persistence_mgr.serialize_model = serialize
    models = await ap.llm_model_service.get_llm_models(WORKSPACE_A)
    assert {item['uuid'] for item in models} == {'model-a', 'second-model'}
    assert sum(call.args[0] is ModelProvider for call in serialize.call_args_list) == 1

    model = await ap.llm_model_service.get_llm_model(WORKSPACE_A, 'model-a')
    provider = await ap.provider_service.get_provider(WORKSPACE_A, 'provider-a')
    assert provider['name'] == 'models.invalid:8080'
    assert provider['base_url'] == MASKED_URL
    assert provider['api_keys'] == ['***', '***']
    assert model['provider'] == models[0]['provider'] == models[1]['provider'] == provider
    assert await ap.provider_service.get_providers(WORKSPACE_A) == [provider]

    models[0]['provider']['api_keys'].clear()
    assert models[1]['provider']['api_keys'] == ['***', '***']
    privileged = await ap.llm_model_service.get_llm_models(WORKSPACE_A, include_secret=True)
    assert all(item['provider']['base_url'] == RAW_URL for item in privileged)
    assert all(item['provider']['api_keys'] == ['key-one', 'key-two'] for item in privileged)


async def test_provider_edit_restores_each_masked_occurrence_from_its_own_row(tenant_services):
    ap, engine = tenant_services
    await _seed_legacy_provider(engine)
    service = ap.provider_service
    lookup = AsyncMock(wraps=service.get_provider)
    service.get_provider = lookup
    await service.update_provider(
        WORKSPACE_A,
        'provider-a',
        {
            'workspace_uuid': WORKSPACE_B,
            'base_url': 'https://***@models.invalid:8080/v2?token=replaced&token=***&region=uk',
            'api_keys': ['***', 'replacement'],
        },
    )
    lookup.assert_awaited_once_with(WORKSPACE_A, 'provider-a', include_secret=True)
    async with engine.connect() as conn:
        row = (await conn.execute(sa.select(ModelProvider).where(ModelProvider.uuid == 'provider-a'))).mappings().one()
    assert row['workspace_uuid'] == WORKSPACE_A
    assert row['name'] == 'models.invalid:8080'
    assert row['base_url'] == 'https://user:password@models.invalid:8080/v2?token=replaced&token=second&region=uk'
    assert row['api_keys'] == ['key-one', 'replacement']


async def test_masked_url_roundtrip_preserves_encoding_and_stays_on_its_endpoint(tenant_services):
    ap, engine = tenant_services
    service = ap.provider_service
    raw_url = 'https://models.invalid/v1?q=a%20b&token=x%2fy'
    await service.update_provider(WORKSPACE_A, 'provider-a', {'base_url': raw_url})
    public = await service.get_provider(WORKSPACE_A, 'provider-a')
    await service.update_provider(WORKSPACE_A, 'provider-a', {'base_url': public['base_url']})
    for endpoint in ('http://models.invalid', 'https://other.invalid', 'https://models.invalid:8080'):
        with pytest.raises(ValueError, match='explicit URL credentials'):
            await service.update_provider(WORKSPACE_A, 'provider-a', {'base_url': endpoint + '/?token=***'})
    async with engine.connect() as conn:
        assert await conn.scalar(sa.select(ModelProvider.base_url).where(ModelProvider.uuid == 'provider-a')) == raw_url
    replacement = 'https://other.invalid/v1?token=new'
    await service.update_provider(WORKSPACE_A, 'provider-a', {'base_url': replacement})
    assert (await service.get_provider(WORKSPACE_A, 'provider-a', include_secret=True))['base_url'] == replacement


@pytest.mark.parametrize(
    'config',
    [
        {'base_url': 'https://models.invalid/v1?token=***'},
        {'base_url': 'https://***@models.invalid/v1'},
        {'api_keys': ['  ***  ']},
    ],
)
async def test_unmatched_credentials_never_reach_storage_or_runtime(tenant_services, config):
    ap, engine = tenant_services
    with pytest.raises(ValueError, match='Masked'):
        await ap.provider_service.create_provider(
            WORKSPACE_A, {'name': 'invalid', 'requester': 'test', 'base_url': '', **config}
        )
    with pytest.raises(ValueError, match='Masked'):
        await ap.provider_service.update_provider(WORKSPACE_A, 'provider-a', config)

    async with engine.connect() as conn:
        rows = (await conn.execute(sa.select(ModelProvider).where(ModelProvider.workspace_uuid == WORKSPACE_A))).all()
    assert [(row.uuid, row.api_keys, row.base_url) for row in rows] == [
        ('provider-a', ['secret-a'], 'https://a.invalid')
    ]
    ap.model_mgr.load_provider.assert_not_awaited()
    ap.model_mgr.reload_provider.assert_not_awaited()


async def test_inline_provider_name_keeps_the_host_and_port(tenant_services):
    ap, engine = tenant_services
    uid = await ap.provider_service.find_or_create_provider(WORKSPACE_A, 'test', RAW_URL, [])
    async with engine.connect() as conn:
        row = (await conn.execute(sa.select(ModelProvider).where(ModelProvider.uuid == uid))).mappings().one()
    assert row['name'] == 'models.invalid:8080'
    assert row['base_url'] == RAW_URL


async def test_scan_failure_logs_provider_identity_without_requester_credentials(tenant_services, caplog):
    import quart

    from langbot.pkg.api.http.controller.groups.provider.providers import ModelProvidersRouterGroup

    ap, _ = tenant_services
    ap.logger = logging.getLogger(__name__)
    ipv6_url = 'https://[::1]:8443/v1?api_key=ipv6-secret-token'
    ap.model_mgr.load_provider.return_value = SimpleNamespace(
        token_mgr=SimpleNamespace(tokens=[]),
        requester=SimpleNamespace(
            scan_models=AsyncMock(
                side_effect=RuntimeError(f'request failed for {RAW_URL} and {ipv6_url} with secret-a')
            )
        ),
    )
    with caplog.at_level(logging.WARNING), pytest.raises(ValueError) as exc_info:
        await ap.provider_service.scan_provider_models(WORKSPACE_A, 'provider-a')
    assert 'provider-a' in caplog.text
    assert 'RuntimeError' in caplog.text
    assert str(exc_info.value) == 'Failed to scan models from provider'
    for leaked in ('password', 'token=first', 'ipv6-secret-token', 'secret-a', 'models.invalid', '[::1]'):
        assert leaked not in caplog.text
        assert leaked not in str(exc_info.value)

    # Verify the HTTP route returns a fixed safe 400 JSON body without raw exception details.
    app = quart.Quart(__name__)
    account = SimpleNamespace(uuid='account-a', user='user@example.com')
    access = SimpleNamespace(
        workspace=SimpleNamespace(uuid=WORKSPACE_A),
        membership=SimpleNamespace(uuid='membership-a', role='owner', projection_revision=1),
        execution=SimpleNamespace(instance_uuid='instance-a', placement_generation=1),
    )
    ap.user_service = SimpleNamespace(get_authenticated_account=AsyncMock(return_value=account))
    ap.apikey_service = SimpleNamespace(authenticate_api_key=AsyncMock(return_value=None))
    ap.workspace_collaboration_service = SimpleNamespace(resolve_account_workspace=AsyncMock(return_value=access))
    group = ModelProvidersRouterGroup(ap, app)
    await group.initialize()
    client = app.test_client()
    response = await client.get(
        '/api/v1/provider/providers/provider-a/scan-models',
        headers={'Authorization': 'Bearer test-token'},
    )
    assert response.status_code == 400
    body = await response.get_json()
    assert body['msg'] == 'Failed to scan models from provider'
    for leaked in ('password', 'token=first', 'ipv6-secret-token', 'secret-a', 'models.invalid', '[::1]'):
        assert leaked not in body['msg']


async def test_scan_failure_preserves_codex_sign_in_prompt(tenant_services):
    from langbot.pkg.provider.modelmgr.codex_auth import LOGIN_REQUIRED
    from langbot.pkg.provider.modelmgr.codex_errors import CodexProviderError

    ap, _ = tenant_services
    for error in (
        ValueError(LOGIN_REQUIRED),
        CodexProviderError(LOGIN_REQUIRED, 400, 'codex_reauthentication_required'),
    ):
        ap.model_mgr.load_provider.return_value = SimpleNamespace(
            token_mgr=SimpleNamespace(tokens=[]),
            requester=SimpleNamespace(scan_models=AsyncMock(side_effect=error)),
        )
        with pytest.raises(ValueError) as exc_info:
            await ap.provider_service.scan_provider_models(WORKSPACE_A, 'provider-a')
        assert str(exc_info.value) == LOGIN_REQUIRED


def _context(*permissions):
    return RequestContext(
        'instance-a',
        1,
        'request-a',
        'api-key',
        PrincipalContext(PrincipalType.API_KEY, api_key_uuid='test-key'),
        WorkspaceContext(WORKSPACE_A, None, None, frozenset(permissions)),
    )


@pytest.fixture
def api(tenant_services):
    ap, _ = tenant_services
    ap.workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(return_value=SimpleNamespace(instance_uuid='instance-a'))
    )
    ap.embedding_models_service = EmbeddingModelsService(ap)
    ap.rerank_models_service = RerankModelsService(ap)
    ap.asr_models_service = ASRModelsService(ap)
    ap.tts_models_service = TTSModelsService(ap)
    return ApplicationAPI(ap, operations=operations())


@pytest.mark.parametrize(
    ('kind', 'model'),
    [('llm', LLMModel), ('embedding', EmbeddingModel), ('rerank', RerankModel), ('asr', ASRModel), ('tts', TTSModel)],
)
async def test_secret_permission_is_separate_from_view_and_resource_management(api, tenant_services, kind, model):
    _, engine = tenant_services
    await _seed_legacy_provider(engine)
    if model is not LLMModel:
        async with engine.begin() as conn:
            await conn.execute(
                sa.insert(model).values(uuid='m', workspace_uuid=WORKSPACE_A, provider_uuid='provider-a', name='Model')
            )
    reader = _context(Permission.RESOURCE_VIEW, Permission.RESOURCE_MANAGE)
    operation = f'model.{kind}.list'
    public = await api.execute(operation, reader, {})
    assert [item['provider']['base_url'] for item in public] == [MASKED_URL]
    with pytest.raises(ApplicationAPIException) as denied:
        await api.execute(operation, reader, {'include_secret': True})
    assert denied.value.error.code == 'permission_denied'
    manager = _context(Permission.RESOURCE_VIEW, Permission.PROVIDER_SECRET_MANAGE)
    result = await api.execute(operation, manager, {'include_secret': True})
    assert [item['provider']['api_keys'] for item in result] == [['key-one', 'key-two']]
    assert result[0]['provider']['base_url'] == RAW_URL


async def test_empty_model_list_does_not_read_providers(tenant_services):
    ap, _ = tenant_services
    execute = AsyncMock(wraps=ap.persistence_mgr.execute_async)
    ap.persistence_mgr.execute_async = execute
    assert await ASRModelsService(ap).get_asr_models(WORKSPACE_A) == []
    execute.assert_awaited_once()


@pytest.mark.parametrize(
    ('operation', 'arguments'),
    [
        ('provider.list', {'workspace_uuid': WORKSPACE_B}),
        ('model.llm.list', {'include_secret': 'true'}),
        ('model.llm.create', {'model_data': {}, 'preserve_uuid': True}),
        ('provider.delete', {'provider_uuid': 'provider-b', 'cascade': 'false'}),
    ],
)
async def test_operation_rejects_invalid_input_before_dispatch(api, operation, arguments):
    with pytest.raises(ApplicationAPIException) as invalid:
        await api.execute(operation, _context(*Permission), arguments)
    assert invalid.value.error.code == 'invalid_input'


async def test_model_operations_check_tenant_before_revealing_or_deleting_resources(api, tenant_services):
    ap, engine = tenant_services
    manager = _context(Permission.RESOURCE_VIEW, Permission.PROVIDER_SECRET_MANAGE, Permission.RESOURCE_MANAGE)
    for operation, arguments in (
        ('model.llm.get', {'model_uuid': 'model-b', 'include_secret': True}),
        ('provider.get', {'provider_uuid': 'provider-b', 'include_secret': True}),
        ('model.llm.delete', {'model_uuid': 'model-b'}),
        ('provider.delete', {'provider_uuid': 'provider-b', 'cascade': True}),
    ):
        with pytest.raises(ApplicationAPIException) as missing:
            await api.execute(operation, manager, arguments)
        assert missing.value.error.code == 'resource_not_found'
    async with engine.connect() as conn:
        assert await conn.scalar(sa.select(LLMModel.uuid).where(LLMModel.workspace_uuid == WORKSPACE_B)) == 'model-b'
        assert await conn.scalar(sa.select(ModelProvider.api_keys).where(ModelProvider.uuid == 'provider-b')) == [
            'secret-b'
        ]
    ap.model_mgr.remove_llm_model.assert_not_awaited()
    ap.model_mgr.remove_provider.assert_not_awaited()
