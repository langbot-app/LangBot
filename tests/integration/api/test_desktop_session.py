import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from quart import Quart

from langbot.pkg.api.http.controller.groups.user import UserRouterGroup
from langbot.pkg.api.http.service.user import UserService
from langbot.pkg.entity.errors.account import AccountEmailMismatchError, SpaceAccountNotRegisteredError
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.utils import constants
from langbot.pkg.workspace.collaboration import WorkspaceCollaborationService
from langbot.pkg.workspace.service import WorkspaceService


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
BASE = '/api/v1/user'
REDIRECT = 'http://localhost/auth/space/callback'
KEY = 'test-launcher-' + 'a' * 32
HEADERS = {'X-LangBot-Launcher': KEY}


@pytest.fixture
async def desktop(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # Native installs resolve the data root through LANGBOT_DATA_ROOT, not cwd.
    monkeypatch.setenv('LANGBOT_DATA_ROOT', str(tmp_path / 'data'))
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data/desktop-launcher.key').write_text(KEY)
    monkeypatch.setattr(constants, 'instance_id', 'desktop-test')
    app = SimpleNamespace(
        logger=logging.getLogger(__name__),
        instance_config=SimpleNamespace(
            data={
                'database': {'use': 'sqlite', 'sqlite': {'path': str(tmp_path / 'instance.db')}},
                'system': {'jwt': {'secret': 'test-only-secret-for-desktop-session', 'expire': 3600}},
                'api': {'global_api_key': 'test-global'},
            }
        ),
        space_service=SimpleNamespace(
            get_oauth_authorize_url=lambda redirect, state: f'https://space.example/?state={state}',
            exchange_oauth_code=AsyncMock(return_value={'access_token': 'access', 'refresh_token': 'refresh'}),
            get_user_info_raw=AsyncMock(
                return_value={'account': {'uuid': 'space-owner', 'email': 'owner@example.com'}}
            ),
        ),
        provider_service=AsyncMock(),
    )
    app.persistence_mgr = PersistenceManager(app)
    await app.persistence_mgr.initialize()
    try:
        app.workspace_service = WorkspaceService(app, instance_uuid='desktop-test')
        await app.workspace_service.ensure_singleton_workspace()
        app.workspace_collaboration_service = WorkspaceCollaborationService(app, app.workspace_service)
        app.user_service = UserService(app)
        server = Quart(__name__)
        await UserRouterGroup(app, server).initialize()
        yield app, server.test_client()
    finally:
        await app.persistence_mgr.get_db_engine().dispose()


async def authorize(client, headers, mode='login'):
    path = 'bind-authorize-url' if mode == 'bind' else 'authorize-url'
    redirect = REDIRECT + ('?mode=bind' if mode == 'bind' else '')
    response = await client.get(
        f'{BASE}/space/{path}', query_string={'handoff': '1', 'redirect_uri': redirect}, headers=headers
    )
    return (await response.get_json())['data']


async def callback(client, issued, mode='login'):
    state = parse_qs(urlsplit(issued['authorize_url']).query)['state'][0]
    path = 'bind-space' if mode == 'bind' else 'space/callback'
    return await client.post(f'{BASE}/{path}', json={'state': state, 'code': 'v4_example'})


async def poll(client, issued, headers=HEADERS):
    return await client.post(f'{BASE}/space/handoff/poll', json=issued['handoff'], headers=headers)


async def test_empty_instance_to_authenticated_window(desktop):
    app, client = desktop
    assert not await app.user_service.is_initialized()
    issued = await authorize(client, HEADERS)
    assert (await (await poll(client, issued)).get_json())['data'] == {'status': 'pending'}
    browser = await callback(client, issued)
    assert (await browser.get_json())['data'] == {'handoff': 'completed'}
    result = (await (await poll(client, issued)).get_json())['data']['result']
    assert (await poll(client, issued)).status_code == 404
    headers = {**HEADERS, 'Authorization': 'Bearer ' + result['token']}
    session = await client.post(f'{BASE}/launcher-session', headers=headers)
    data = (await session.get_json())['data']
    assert data['expires_in'] == 60
    redeem = BASE + '/launcher-session/redeem'
    redeemed = (await (await client.post(redeem, json=data)).get_json())['data']
    info = await client.get(f'{BASE}/info', headers={'Authorization': 'Bearer ' + redeemed['token']})
    account = (await info.get_json())['data']
    assert account['user'] == redeemed['user'] == 'owner@example.com'
    (access,) = await app.workspace_collaboration_service.list_account_workspaces(account['account_uuid'])
    assert access.membership.role == 'owner'
    assert (await client.post(redeem, json=data)).status_code == 404


@pytest.mark.parametrize('mode', ['missing', 'short', 'wrong', 'no-header', 'cloud'])
async def test_disabled_or_unauthorized(desktop, tmp_path, mode):
    app, client = desktop
    key = tmp_path / 'data/desktop-launcher.key'
    headers = HEADERS
    if mode == 'missing':
        key.unlink()
    elif mode == 'short':
        key.write_text('short')
    elif mode == 'wrong':
        headers = {'X-LangBot-Launcher': 'wrong'}
    elif mode == 'no-header':
        headers = {}
    else:
        app.deployment = SimpleNamespace(mode='cloud')
    assert set(await authorize(client, headers)) == {'authorize_url'}
    assert (await client.post(BASE + '/launcher-session', headers=headers)).status_code == 404
    assert (await poll(client, {'handoff': {}}, headers)).status_code == 404


async def test_launcher_requires_valid_jwt(desktop):
    app, client = desktop
    app.instance_config.data['system']['jwt']['expire'] = -1
    expired = await app.user_service.generate_jwt_token('expired@example.com')
    for credential in ['', 'test-global', 'lbk_workspace', expired]:
        response = await client.post(
            BASE + '/launcher-session', headers={**HEADERS, 'Authorization': 'Bearer ' + credential}
        )
        assert response.status_code == 401


async def test_login_failure_and_poll_throttle(desktop):
    app, client = desktop
    issued = await authorize(client, HEADERS)
    for _ in range(2):
        assert (await poll(client, issued)).status_code == 200
    assert (await poll(client, issued)).status_code == 429
    issued = await authorize(client, HEADERS)
    app.user_service.authenticate_space_user = AsyncMock(side_effect=SpaceAccountNotRegisteredError())
    browser = await (await callback(client, issued)).get_json()
    assert browser['code'] == 'space_account_not_registered'
    assert (await (await poll(client, issued)).get_json())['data'] == {'status': 'failed', 'error': browser}
    assert (await poll(client, issued)).status_code == 404


async def test_bind_handoff_success_and_email_mismatch(desktop):
    app, client = desktop
    await app.user_service.create_user('local@example.com', 'local-only-password')
    local = await app.user_service.get_user_by_email('local@example.com')
    token = await app.user_service.generate_jwt_token(local)
    headers = {**HEADERS, 'Authorization': 'Bearer ' + token}
    issued = await authorize(client, headers, 'bind')
    app.user_service.bind_space_account = AsyncMock(side_effect=AccountEmailMismatchError())
    response = await callback(client, issued, 'bind')
    assert response.status_code == 409
    error = await response.get_json()
    assert error['code'] == 'space_account_email_mismatch'
    assert (await (await poll(client, issued)).get_json())['data'] == {'status': 'failed', 'error': error}

    issued = await authorize(client, headers, 'bind')
    local.account_type = 'space'
    app.user_service.bind_space_account = AsyncMock(return_value=local)
    assert (await (await callback(client, issued, 'bind')).get_json())['data'] == {'handoff': 'completed'}
    result = (await (await poll(client, issued)).get_json())['data']['result']
    assert result['account_type'] == 'space'
    assert await app.user_service.verify_jwt_token(result['token']) == local.user


async def test_unexpected_callback_error_fails_handoff(desktop):
    app, client = desktop
    issued = await authorize(client, HEADERS)
    app.user_service.authenticate_space_user = AsyncMock(side_effect=RuntimeError('boom'))
    assert (await callback(client, issued)).status_code == 500
    outcome = (await (await poll(client, issued)).get_json())['data']
    assert outcome['status'] == 'failed'
    assert outcome['error']['code'] == 'internal_error'
