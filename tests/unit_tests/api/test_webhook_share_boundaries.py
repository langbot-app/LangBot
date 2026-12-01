from __future__ import annotations

import io
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy

from langbot.pkg.api.context import PrincipalContext, PrincipalType
from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.context import ExecutionContext, RequestContext, WorkspaceContext
from langbot.pkg.api.http.service import space_share as share
from langbot.pkg.api.http.service.tenant import require_workspace_uuid, scope_statement
from langbot.pkg.api.http.service.webhook import WebhookService


pytestmark = pytest.mark.asyncio

WORKSPACE_A = 'workspace-a'
WORKSPACE_B = 'workspace-b'


class _TenantRow:
    workspace_uuid = sqlalchemy.column('workspace_uuid')


def _request_context(workspace_uuid: str) -> RequestContext:
    return RequestContext(
        instance_uuid='instance-test',
        placement_generation=1,
        request_id='request-test',
        auth_type='user_token',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='account-test'),
        workspace=WorkspaceContext(workspace_uuid, 'membership-test', 'owner', frozenset()),
    )


def _result(*, items=(), first=None, scalar=None, rowcount=1, inserted_id=7):
    return SimpleNamespace(
        all=lambda: list(items),
        first=lambda: first,
        scalar=lambda: scalar,
        rowcount=rowcount,
        inserted_primary_key=[inserted_id],
    )


def _webhook_entity(webhook_id: int = 7, *, url: str = 'https://hooks.example.test/incoming'):
    return SimpleNamespace(
        id=webhook_id,
        workspace_uuid=WORKSPACE_A,
        name='alerts',
        url=url,
        description='Alert destination',
        enabled=True,
    )


def _service(execute_async: AsyncMock, *, config: dict | None = None) -> WebhookService:
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(data=config or {}),
        persistence_mgr=SimpleNamespace(
            execute_async=execute_async,
            serialize_model=Mock(
                side_effect=lambda _model, entity: {
                    'id': entity.id,
                    'workspace_uuid': entity.workspace_uuid,
                    'name': entity.name,
                    'url': entity.url,
                    'description': entity.description,
                    'enabled': entity.enabled,
                }
            ),
        ),
    )
    return WebhookService(ap)


@pytest.mark.parametrize(
    ('context', 'expected'),
    [
        ('  workspace-a  ', WORKSPACE_A),
        (
            ExecutionContext(
                instance_uuid='instance-test',
                workspace_uuid='  workspace-b  ',
                placement_generation=1,
            ),
            WORKSPACE_B,
        ),
        (WorkspaceContext('  workspace-c  ', None, 'viewer', frozenset()), 'workspace-c'),
        (_request_context('  workspace-d  '), 'workspace-d'),
    ],
)
def test_require_workspace_uuid_normalizes_every_supported_context(context, expected):
    assert require_workspace_uuid(context) == expected


@pytest.mark.parametrize('context', [None, object(), '   '])
def test_require_workspace_uuid_fails_closed_without_a_tenant(context):
    with pytest.raises(WorkspaceRequiredError):
        require_workspace_uuid(context)


def test_scope_statement_uses_only_the_normalized_workspace_uuid():
    statement = scope_statement(sqlalchemy.select(_TenantRow.workspace_uuid), _TenantRow, '  workspace-a  ')

    assert statement.compile().params == {'workspace_uuid_1': WORKSPACE_A}
    assert 'workspace_uuid = :workspace_uuid_1' in str(statement)


async def test_webhook_read_masks_url_unless_secret_is_explicitly_requested():
    entity = _webhook_entity()
    execute_async = AsyncMock(return_value=_result(first=entity))
    service = _service(execute_async)

    masked = await service.get_webhook(WORKSPACE_A, entity.id)
    revealed = await service.get_webhook(WORKSPACE_A, entity.id, include_secret=True)

    assert masked['url'] == '***'
    assert revealed['url'] == entity.url
    assert masked['workspace_uuid'] == WORKSPACE_A


async def test_webhook_create_binds_insert_and_readback_to_the_calling_workspace():
    entity = _webhook_entity()
    execute_async = AsyncMock(
        side_effect=[
            _result(scalar=0),
            _result(inserted_id=entity.id),
            _result(first=entity),
        ]
    )
    service = _service(execute_async)

    created = await service.create_webhook(WORKSPACE_A, 'alerts', entity.url)

    insert_statement = execute_async.await_args_list[1].args[0]
    readback_statement = execute_async.await_args_list[2].args[0]
    insert_params = insert_statement.compile().params
    assert insert_params['workspace_uuid'] == WORKSPACE_A
    assert insert_params['url'] == entity.url
    assert WORKSPACE_A in readback_statement.compile().params.values()
    assert created['id'] == entity.id


async def test_webhook_update_preserves_masked_url_and_keeps_tenant_predicate():
    entity = _webhook_entity()
    execute_async = AsyncMock(side_effect=[_result(first=entity), _result(rowcount=1)])
    service = _service(execute_async)

    assert await service.update_webhook(WORKSPACE_A, entity.id, url='***') is True

    update_statement = execute_async.await_args_list[1].args[0]
    params = update_statement.compile().params
    assert entity.url in params.values()
    assert entity.id in params.values()
    assert WORKSPACE_A in params.values()


async def test_webhook_rejects_a_masked_url_without_an_existing_secret():
    execute_async = AsyncMock(return_value=_result(scalar=0))
    service = _service(execute_async)

    with pytest.raises(ValueError, match='Masked secret has no existing value'):
        await service.create_webhook(WORKSPACE_A, 'alerts', '***')

    execute_async.assert_awaited_once()


async def test_enabled_webhooks_filter_enabled_rows_and_apply_workspace_limit():
    enabled = _webhook_entity()
    execute_async = AsyncMock(return_value=_result(items=[enabled]))
    service = _service(execute_async, config={'webhooks': {'max_per_workspace': 2}})

    result = await service.get_enabled_webhooks(WORKSPACE_A)

    statement = execute_async.await_args.args[0]
    compiled = statement.compile()
    assert result == [
        {
            'id': enabled.id,
            'workspace_uuid': WORKSPACE_A,
            'name': 'alerts',
            'url': enabled.url,
            'description': enabled.description,
            'enabled': True,
        }
    ]
    assert WORKSPACE_A in compiled.params.values()
    assert statement._limit_clause.value == 2
    assert 'webhooks.enabled = true' in str(statement)


async def test_webhook_service_does_not_query_without_workspace_context():
    execute_async = AsyncMock()
    service = _service(execute_async)

    with pytest.raises(WorkspaceRequiredError):
        await service.get_webhooks(None)

    execute_async.assert_not_awaited()


def _mcp_server(url: str, *, timeout=30, headers: dict | None = None) -> dict:
    return {
        'mode': 'remote',
        'extra_args': {'url': url, 'timeout': timeout, 'headers': headers or {}},
    }


@pytest.mark.parametrize(
    'url',
    [
        'http://mcp.example.com/sse',
        'https://127.0.0.1/sse',
        'https://localhost/sse',
        'https://service.internal/sse',
        'https://user:password@mcp.example.com/sse',
    ],
)
def test_mcp_public_url_boundary_rejects_non_https_private_or_userinfo_urls(url):
    with pytest.raises(share.ShareError):
        share.sanitize_mcp_server(_mcp_server(url), None)


def test_mcp_timeout_is_included_only_inside_the_documented_bounds():
    for timeout, expected in [(0, None), (600, 600), (601, None), (-1, None), ('30', None)]:
        payload = share.sanitize_mcp_server(_mcp_server('https://mcp.example.com/sse', timeout=timeout), None)[
            'payload'
        ]
        assert payload.get('timeout') == expected


def test_mcp_sensitive_header_names_get_unique_required_placeholders():
    output = share.sanitize_mcp_server(
        _mcp_server(
            'https://mcp.example.com/sse',
            headers={
                'X-Api-Key': 'first-secret-value',
                'X-Api_Key': 'second-secret-value',
                'Accept': 'application/json',
            },
        ),
        None,
    )

    payload = output['payload']
    names = {item['name'] for item in payload['required_inputs']}
    assert names == {'X_API_KEY', 'X_API_KEY_2'}
    assert payload['headers']['X-Api-Key'] == '${X_API_KEY}'
    assert payload['headers']['X-Api_Key'] == '${X_API_KEY_2}'
    assert payload['headers']['Accept'] == 'application/json'
    assert all(secret['secret'] and secret['required'] for secret in payload['required_inputs'])


def test_prompt_payload_counts_utf8_bytes_and_deduplicates_variables():
    exact, findings = share.build_prompt_payload(
        {
            'kind': 'agent',
            'messages': [{'role': 'system', 'content': 'é' * 16384}],
        }
    )

    deduplicated, _ = share.build_prompt_payload(
        {
            'kind': 'agent',
            'messages': [
                {'role': 'system', 'content': 'Use {{customer}}'},
                {'role': 'user', 'content': '{{customer}}'},
            ],
            'variables': [{'name': 'customer', 'description': 'Customer name'}],
        }
    )

    assert exact['variables'] == []
    assert deduplicated['variables'] == [{'name': 'customer', 'description': 'Customer name'}]
    assert findings == []
    with pytest.raises(share.ShareError, match='larger than 32 KB'):
        share.build_prompt_payload({'kind': 'agent', 'messages': [{'role': 'system', 'content': 'é' * 16385}]})


def test_skill_zip_size_limit_fails_before_archive_parsing():
    with pytest.raises(share.ShareError, match='larger than 10 MB'):
        share.inspect_skill_zip(b'x' * (share.MAX_SKILL_BYTES + 1))


def test_skill_zip_reports_files_and_masks_credential_findings():
    package = io.BytesIO()
    with zipfile.ZipFile(package, 'w') as archive:
        archive.writestr('skill/SKILL.md', 'token ghp_abcdefghijklmnopqrstuvwxyz0123456789')
        archive.writestr('skill/data.bin', b'\x00\x01')

    result = share.inspect_skill_zip(package.getvalue())

    assert [item['path'] for item in result['files']] == ['skill/SKILL.md', 'skill/data.bin']
    assert result['findings'][0]['kind'] == 'github_token'
    assert 'abcdefghijklmnopqrstuvwxyz0123456789' not in result['findings'][0]['excerpt']


def test_share_metadata_truncates_tags_and_localized_fields():
    result = share.validate_share_metadata(
        {
            'name': 'My-Share',
            'label': {'en_US': 'L' * 600, 'zh_Hans': '中文'},
            'description': {'en_US': 'D' * 600},
            'tags': [f'tag-{index}' for index in range(10)],
            'changelog': 'C' * 5000,
        }
    )

    assert result['name'] == 'my-share'
    assert len(result['label']['en_US']) == 500
    assert result['label']['zh_Hans'] == '中文'
    assert len(result['tags']) == 8
    assert len(result['changelog']) == 4000


async def test_space_access_token_prefers_bound_member_over_workspace_owner():
    member = SimpleNamespace(account_type='space', user='member-user')
    user_service = SimpleNamespace(
        get_user_by_uuid=AsyncMock(return_value=member),
        get_workspace_owner=AsyncMock(),
    )
    space_service = SimpleNamespace(get_valid_access_token=AsyncMock(return_value='member-token'))
    application = SimpleNamespace(user_service=user_service, space_service=space_service)

    token = await share.resolve_space_access_token(application, _request_context(WORKSPACE_A))

    assert token == 'member-token'
    user_service.get_user_by_uuid.assert_awaited_once_with('account-test')
    user_service.get_workspace_owner.assert_not_awaited()


async def test_space_access_token_falls_back_to_owner_for_non_space_member():
    member = SimpleNamespace(account_type='password', user='local-user')
    owner = SimpleNamespace(user='owner-user')
    user_service = SimpleNamespace(
        get_user_by_uuid=AsyncMock(return_value=member),
        get_workspace_owner=AsyncMock(return_value=owner),
    )
    space_service = SimpleNamespace(get_valid_access_token=AsyncMock(return_value='owner-token'))
    application = SimpleNamespace(user_service=user_service, space_service=space_service)

    token = await share.resolve_space_access_token(application, _request_context(WORKSPACE_B))

    assert token == 'owner-token'
    user_service.get_workspace_owner.assert_awaited_once_with(WORKSPACE_B)
    space_service.get_valid_access_token.assert_awaited_once_with('owner-user')


async def test_share_context_without_token_is_disconnected_and_does_not_probe_profile():
    space_service = SimpleNamespace(get_creator_profile=AsyncMock())
    application = SimpleNamespace(
        instance_config=SimpleNamespace(data={'space': {'web_url': 'https://space.example.test///'}}),
        user_service=SimpleNamespace(
            get_user_by_uuid=AsyncMock(return_value=None),
            get_workspace_owner=AsyncMock(return_value=None),
        ),
        space_service=space_service,
    )

    result = await share.share_context(application, _request_context(WORKSPACE_A))

    assert result == {
        'space_connected': False,
        'has_creator_profile': False,
        'creator_slug': None,
        'space_web_url': 'https://space.example.test',
    }
    space_service.get_creator_profile.assert_not_awaited()


@pytest.mark.parametrize(
    ('token', 'profile', 'status'),
    [
        (None, None, 400),
        ('expired-token', (False, None), 401),
        ('valid-token', (True, None), 400),
    ],
)
async def test_require_creator_token_enforces_connection_and_creator_profile(monkeypatch, token, profile, status):
    resolver = AsyncMock(return_value=token)
    monkeypatch.setattr(share, 'resolve_space_access_token', resolver)
    application = SimpleNamespace(space_service=SimpleNamespace(get_creator_profile=AsyncMock(return_value=profile)))

    with pytest.raises(share.ShareError) as error:
        await share.require_creator_token(application, _request_context(WORKSPACE_A))

    assert error.value.status == status
    if token is None:
        application.space_service.get_creator_profile.assert_not_awaited()
