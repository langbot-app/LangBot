"""High-signal mutation guards for controllers, LiteLLM, and i18n."""

from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import quart

from langbot.pkg import i18n
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.controller.groups.apikeys import ApiKeysRouterGroup
from langbot.pkg.api.http.controller.groups.files import FilesRouterGroup, _storage_owner
from langbot.pkg.api.http.controller.groups.plugins import (
    _get_request_origin,
    _is_plugin_not_installed,
)
from langbot.pkg.api.http.controller.groups.skills import SkillsRouterGroup
from langbot.pkg.api.http.controller.groups.survey import SurveyRouterGroup
from langbot.pkg.api.http.controller import group as group_module
from langbot.pkg.provider.modelmgr.requesters.litellmchat import LiteLLMRequester, _StreamToolCalls


CONTEXT = RequestContext(
    instance_uuid='instance-a',
    placement_generation=2,
    request_id='request-a',
    auth_type='user_token',
    principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='account-a'),
    workspace=WorkspaceContext(
        'workspace-a',
        'membership-a',
        'owner',
        frozenset({'api_key.manage', 'resource.view', 'resource.manage'}),
    ),
)


@pytest.fixture(autouse=True)
def patch_workspace_language(monkeypatch):
    monkeypatch.setattr(group_module, 'get_workspace_language', AsyncMock(return_value='en_US'))


async def _client(router_cls, ap):
    app = quart.Quart(__name__)
    router = router_cls(ap, app)
    router._authenticate_account = AsyncMock(return_value=(SimpleNamespace(uuid='account-a'), 'test-user@example.com'))
    router._resolve_account_context = AsyncMock(return_value=CONTEXT)
    router._authenticate_support_admin = AsyncMock(return_value=None)
    router._authenticate_api_key = AsyncMock(return_value=CONTEXT)
    await router.initialize()
    return app.test_client(), router


def test_i18n_normalizes_aliases_and_preserves_scope_and_literal_custom_braces():
    assert i18n.normalize_language('zh-CN') == 'zh_Hans'
    assert i18n.normalize_language('unknown-locale') == i18n.DEFAULT_LANGUAGE
    with i18n.language_scope('zh_Hans'):
        assert i18n.t('model not found') == i18n._catalogs['zh_Hans']['Resource not found']
        assert i18n.t('diagnostic {raw}') == 'diagnostic {raw}'
    assert i18n.language.get() == i18n.DEFAULT_LANGUAGE

    query = SimpleNamespace(pipeline_config={'output': {'misc': {'notice': 'Found {count} {literal}'}}})
    with i18n.language_scope('en_US'):
        assert i18n.pipeline_notice(query, 'notice', 'fallback', count=2) == 'Found 2 {literal}'


def test_litellm_stream_tool_calls_synthesize_ids_only_for_named_calls():
    requester = LiteLLMRequester(Mock(), {})
    state = _StreamToolCalls()
    assert (
        requester._normalize_stream_tool_calls(
            [{'index': 0, 'function': {'name': 'lookup', 'arguments': '{"q":"fixture"}'}}], state
        )
        is None
    )
    assert requester._normalize_stream_tool_calls([{'index': 1, 'function': {'arguments': '{}'}}], state) is None
    assert requester._normalize_stream_tool_calls(None, state, final=True) == [
        {
            'id': 'call_0',
            'type': 'function',
            'function': {'name': 'lookup', 'arguments': '{"q":"fixture"}'},
        }
    ]
    assert state.by_index[0].id == 'call_0'


def test_controller_identity_helpers_keep_principal_and_proxy_boundaries():
    assert _storage_owner(CONTEXT) == 'account:account-a'
    api_context = CONTEXT.__class__(
        CONTEXT.instance_uuid,
        CONTEXT.placement_generation,
        CONTEXT.request_id,
        'api_key',
        PrincipalContext(PrincipalType.API_KEY, api_key_uuid='key-a'),
        CONTEXT.workspace,
    )
    assert _storage_owner(api_context) == 'api-key:key-a'
    system_context = CONTEXT.__class__(
        CONTEXT.instance_uuid,
        CONTEXT.placement_generation,
        CONTEXT.request_id,
        'system',
        PrincipalContext(PrincipalType.SYSTEM),
        CONTEXT.workspace,
    )
    assert _storage_owner(system_context) == 'principal:system'
    assert _is_plugin_not_installed(ValueError('Plugin a/b is not installed in this Workspace'))
    assert not _is_plugin_not_installed(ValueError('Plugin a/b failed to load'))


@pytest.mark.asyncio
async def test_plugin_origin_prefers_first_forwarded_values():
    app = quart.Quart(__name__)
    async with app.test_request_context(
        '/', headers={'X-Forwarded-Proto': 'https, http', 'X-Forwarded-Host': 'example.com, proxy.local'}
    ):
        assert _get_request_origin() == 'https://example.com'


@pytest.mark.asyncio
async def test_apikey_route_rejects_invalid_expiry_and_parses_valid_iso_date():
    service = SimpleNamespace(
        create_api_key=AsyncMock(return_value={'id': 1}),
        get_api_keys=AsyncMock(return_value=[]),
    )
    client, _ = await _client(ApiKeysRouterGroup, SimpleNamespace(apikey_service=service))
    headers = {'Authorization': 'Bearer fixture-token'}

    invalid = await client.post('/api/v1/apikeys', headers=headers, json={'name': 'fixture', 'expires_at': 'bad'})
    assert invalid.status_code == 400
    service.create_api_key.assert_not_awaited()

    valid = await client.post(
        '/api/v1/apikeys',
        headers=headers,
        json={'name': 'fixture', 'description': 'example', 'expires_at': '2026-01-01T00:00:00Z'},
    )
    assert valid.status_code == 200
    assert service.create_api_key.await_args.kwargs['expires_at'] == datetime.datetime(
        2026, 1, 1, tzinfo=datetime.timezone.utc
    )


@pytest.mark.asyncio
async def test_file_upload_route_rejects_missing_multipart_file():
    client, _ = await _client(FilesRouterGroup, SimpleNamespace())
    response = await client.post('/api/v1/files/images', headers={'Authorization': 'Bearer fixture-token'})
    assert response.status_code == 200
    payload = await response.get_json()
    assert payload['code'] == 400
    assert 'No image file provided' in payload['msg']


@pytest.mark.asyncio
async def test_skill_lookup_maps_missing_service_result_to_not_found():
    skill_service = SimpleNamespace(get_skill=AsyncMock(return_value=None))
    client, _ = await _client(SkillsRouterGroup, SimpleNamespace(skill_service=skill_service))
    response = await client.get('/api/v1/skills/fixture', headers={'Authorization': 'Bearer fixture-token'})
    assert response.status_code == 404
    assert (await response.get_json())['msg'] == 'Skill not found'


@pytest.mark.asyncio
async def test_survey_respond_requires_id_before_optional_service():
    survey = SimpleNamespace(submit_response=AsyncMock())
    client, _ = await _client(SurveyRouterGroup, SimpleNamespace(survey=survey))
    response = await client.post(
        '/api/v1/survey/respond',
        headers={'Authorization': 'Bearer fixture-token'},
        json={'answers': {'q': 'a'}},
    )
    assert response.status_code == 200
    payload = await response.get_json()
    assert payload['code'] == 1
    survey.submit_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_survey_respond_forwards_login_account():
    survey = SimpleNamespace(submit_response=AsyncMock(return_value=True))
    client, _ = await _client(SurveyRouterGroup, SimpleNamespace(survey=survey))
    response = await client.post(
        '/api/v1/survey/respond',
        headers={'Authorization': 'Bearer fixture-token'},
        json={'survey_id': 's1', 'answers': {'q': 'a'}},
    )
    assert (await response.get_json())['code'] == 0
    survey.submit_response.assert_awaited_once_with(
        'workspace-a', 's1', {'q': 'a'}, True, user_email='test-user@example.com'
    )
