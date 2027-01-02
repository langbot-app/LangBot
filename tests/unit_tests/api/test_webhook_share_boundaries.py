from __future__ import annotations

import io
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.context import PrincipalContext, PrincipalType
from langbot.pkg.api.http.context import RequestContext, WorkspaceContext
from langbot.pkg.api.http.service import space_share as share


WORKSPACE_A = 'workspace-a'
WORKSPACE_B = 'workspace-b'


def _request_context(workspace_uuid: str) -> RequestContext:
    return RequestContext(
        instance_uuid='instance-test',
        placement_generation=1,
        request_id='request-test',
        auth_type='user_token',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='account-test'),
        workspace=WorkspaceContext(workspace_uuid, 'membership-test', 'owner', frozenset()),
    )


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
