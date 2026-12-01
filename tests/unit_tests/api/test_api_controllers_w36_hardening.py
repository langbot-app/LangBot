from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import quart

from langbot.pkg.api.http import authz
from langbot.pkg.api.http.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.controller import group
from langbot.pkg.api.http.controller.groups.logs import LogsRouterGroup
from langbot.pkg.api.http.controller.groups.monitoring import MonitoringRouterGroup
from langbot.pkg.api.http.controller.groups.user import UserRouterGroup


pytestmark = pytest.mark.asyncio


def _context() -> RequestContext:
    return RequestContext(
        instance_uuid='instance-test',
        placement_generation=1,
        request_id='request-test',
        auth_type='user-token',
        principal=PrincipalContext(
            principal_type=PrincipalType.ACCOUNT,
            account_uuid='account-test',
        ),
        workspace=WorkspaceContext(
            workspace_uuid='workspace-test',
            membership_uuid='membership-test',
            role='owner',
            permissions=frozenset(permission.value for permission in authz.Permission),
        ),
    )


async def _authenticated_router(router, monkeypatch):
    context = _context()
    account = SimpleNamespace(uuid='account-test', user='owner@example.com')
    router._authenticate_account = AsyncMock(return_value=(account, account.user))
    router._resolve_account_context = AsyncMock(return_value=context)
    monkeypatch.setattr(
        'langbot.pkg.api.http.controller.group.get_workspace_language',
        AsyncMock(return_value='en_US'),
    )
    return context


@pytest.mark.parametrize('authorization', ['Bearer', 'Bearer token with spaces', 'Token Bearer token'])
def test_bearer_parser_rejects_ambiguous_authorization_headers(authorization):
    parser = getattr(group.RouterGroup, '_extract_bearer_token', None)
    assert parser is not None
    assert parser(authorization) is None
    assert parser('Bearer valid.jwt.token') == 'valid.jwt.token'


class _JSONProbeRouter(group.RouterGroup):
    name = 'w36-json-probe'
    path = '/api/v1/w36-json-probe'

    async def initialize(self):
        @self.route('', methods=['POST'], auth_type=group.AuthType.NONE)
        async def _():
            payload = await quart.request.json
            return self.success(data={'ok': payload.get('ok')})


@pytest.mark.parametrize('body', [[], '{'])
async def test_api_json_routes_reject_non_object_or_malformed_json(body):
    application = SimpleNamespace(logger=Mock())
    app = quart.Quart(__name__)
    await _JSONProbeRouter(application, app).initialize()

    if body == '{':
        response = await app.test_client().post(
            '/api/v1/w36-json-probe',
            data=body,
            headers={'Content-Type': 'application/json'},
        )
    else:
        response = await app.test_client().post('/api/v1/w36-json-probe', json=body)

    assert response.status_code == 400
    assert (await response.get_json())['code'] == 'invalid_request'


async def test_logs_reject_invalid_pagination_before_cache_access(monkeypatch):
    application = SimpleNamespace(
        logger=Mock(),
        workspace_service=SimpleNamespace(
            get_local_execution_binding=AsyncMock(),
        ),
        log_cache=SimpleNamespace(get_log_by_pointer=Mock()),
    )
    app = quart.Quart(__name__)
    router = LogsRouterGroup(application, app)
    await _authenticated_router(router, monkeypatch)
    await router.initialize()

    response = await app.test_client().get(
        '/api/v1/logs?start_page_number=oops',
        headers={'Authorization': 'Bearer valid-token'},
    )

    assert response.status_code == 400
    assert (await response.get_json())['code'] == 'invalid_pagination'
    application.log_cache.get_log_by_pointer.assert_not_called()


@pytest.mark.parametrize(
    ('path', 'query'),
    [
        ('/api/v1/monitoring/data', {'limit': 'oops'}),
        ('/api/v1/monitoring/export', {'limit': '0'}),
        ('/api/v1/monitoring/feedback', {'offset': '-1'}),
    ],
)
async def test_monitoring_rejects_invalid_pagination_before_service_access(path, query, monkeypatch):
    service = Mock()
    application = SimpleNamespace(logger=Mock(), monitoring_service=service)
    app = quart.Quart(__name__)
    router = MonitoringRouterGroup(application, app)
    await _authenticated_router(router, monkeypatch)
    await router.initialize()

    response = await app.test_client().get(
        path,
        query_string=query,
        headers={'Authorization': 'Bearer valid-token'},
    )

    assert response.status_code == 400
    assert (await response.get_json())['code'] == 'invalid_pagination'
    assert not service.method_calls


def test_space_redirect_is_bound_to_configured_server_origin():
    application = SimpleNamespace(
        instance_config=SimpleNamespace(data={'api': {'webui_url': 'https://ui.example.test'}}),
    )
    router = UserRouterGroup(application, quart.Quart(__name__))

    assert router._validate_space_redirect_uri('https://ui.example.test/auth/space/callback', bind=False)
    with pytest.raises(ValueError):
        router._validate_space_redirect_uri('https://evil.example.test/auth/space/callback', bind=False)
