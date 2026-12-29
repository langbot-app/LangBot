"""Drive the adapter routes as a disposable workspace owner with in-memory providers."""

import asyncio
from contextlib import nullcontext
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
import sqlalchemy as sa
from quart import Quart

from langbot.libs.openclaw_weixin_api.client import OpenClawWeixinClient
from langbot.pkg.api.http.controller.groups.platform.adapters import AdaptersRouterGroup
from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.utils import httpclient
from tests.integration.api.test_workspaces import _auth, new_workspace_api, workspace_api  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
ROOT = '/api/v1/platform/adapters'


@pytest.fixture
async def setup_api(workspace_api):  # noqa: F811
    ap, _, engine, token = workspace_api
    tasks = []

    def create_user_task(coro, **kwargs):
        assert kwargs['kind'] == 'platform-adapter-credential-exchange'
        task = asyncio.create_task(coro)
        tasks.append(task)
        return SimpleNamespace(task=task)

    ap.task_mgr = SimpleNamespace(create_user_task=create_user_task)
    ap.bot_service = BotService(ap)
    app = Quart(__name__)
    await AdaptersRouterGroup(ap, app).initialize()
    client = app.test_client()

    async def request(method, path, *, expected=200, **kwargs):
        result = await client.open(ROOT + path, method=method, headers=_auth(token), **kwargs)
        assert result.status_code == expected
        payload = await result.get_json()
        if expected != 200:
            assert payload['code'] != 0
            return
        assert payload['code'] == 0
        return payload['data']

    try:
        yield SimpleNamespace(ap=ap, client=client, request=request, tasks=tasks, engine=engine)
    finally:
        for sid in list(ap.slack_setup_service.sessions):
            ap.slack_setup_service.discard(sid)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_dingtalk_template_download_is_a_usable_card(setup_api):
    response = await setup_api.client.get(ROOT + '/dingtalk/stream-card-template')
    assert response.status_code == 200
    assert response.mimetype == 'application/json'
    assert response.headers['Content-Disposition'] == 'attachment; filename=dingtalk_stream_card.json'
    template = await response.get_json()
    assert template['type'] == 'im' and template['mode'] == 'card'
    assert json.loads(template['editorData'])['schema']['componentsMap']


async def test_slack_socket_setup_callback_and_cleanup(setup_api, monkeypatch):
    async with setup_api.engine.begin() as conn:
        workspace = (await conn.execute(sa.select(Workspace.uuid))).scalar_one()
        await conn.execute(
            sa.insert(Bot).values(
                workspace_uuid=workspace,
                uuid='slack-draft',
                name='Local draft',
                description='',
                adapter='slack-omni',
                adapter_config={},
                enable=False,
            )
        )
    provider = AsyncMock(
        side_effect=[
            {
                'app_id': 'A01',
                'credentials': {'client_id': 'local', 'client_secret': 'fixture', 'signing_secret': 'test'},
            },
            {'ok': True},
            {'app_id': 'A01', 'token_type': 'bot', 'access_token': 'local-bot'},
        ]
    )
    monkeypatch.setattr(setup_api.ap.slack_setup_service, 'api', provider)
    setup = '/slack/setup'
    redirect = 'http://localhost:5300' + ROOT + setup + '/callback'
    started = await setup_api.request(
        'POST',
        setup,
        json={
            'bot_uuid': 'slack-draft',
            'access_token': 'test-access',
            'refresh_token': 'test-refresh',
            'socket_mode': True,
            'redirect_url': redirect,
        },
    )
    await asyncio.wait_for(setup_api.tasks[0], timeout=3)
    path = setup + '/' + started['session_id']
    waiting = await setup_api.request('GET', path)
    assert waiting['status'] == 'waiting' and 'config' not in waiting
    params = parse_qs(urlsplit(waiting['authorize_url']).query)
    assert params['redirect_uri'] == [redirect]
    assert params['state'] == [started['session_id']]
    updated = json.loads(provider.await_args_list[1].kwargs['manifest'])
    assert updated['settings']['socket_mode_enabled'] is True
    assert 'request_url' not in updated['settings']['event_subscriptions']

    callback = await setup_api.client.get(
        ROOT + setup + '/callback', query_string={'state': params['state'][0], 'code': 'fixture-response'}
    )
    assert callback.status_code == 200
    assert callback.headers['Cache-Control'] == 'no-store'
    assert callback.headers['Referrer-Policy'] == 'no-referrer'
    complete = await setup_api.request('GET', path)
    assert complete['status'] == 'success' and 'authorize_url' not in complete
    assert complete['config']['socket_mode'] is True
    assert [call.args[0] for call in provider.await_args_list] == [
        'apps.manifest.create',
        'apps.manifest.update',
        'oauth.v2.access',
    ]
    await setup_api.request('DELETE', path)
    assert not setup_api.ap.slack_setup_service.sessions
    await setup_api.request('GET', path, expected=404)


async def test_weixin_pairing_request_and_cancellation(setup_api, monkeypatch):
    received = asyncio.Event()

    async def login(self, *, on_qrcode, on_verify_code, **kwargs):
        on_qrcode('data:image/png;base64,TEST', 'https://example.test/qr')
        code = await on_verify_code(False)
        if code == '314159':
            received.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(OpenClawWeixinClient, 'login', login)
    start = '/weixin/login'
    sid = (await setup_api.request('POST', start))['session_id']
    status = start + '/status/' + sid
    waiting = await setup_api.request('GET', status)
    assert waiting['status'] == 'need_verify_code' and waiting['verify_code_retry'] is False
    submitted = await setup_api.request('POST', start + '/verify/' + sid, json={'verify_code': '314159'})
    assert submitted == {'status': 'verifying'}
    await asyncio.wait_for(received.wait(), timeout=3)
    assert (await setup_api.request('GET', status))['status'] == 'verifying'
    await setup_api.request('DELETE', start + '/' + sid)
    await asyncio.wait_for(asyncio.gather(*setup_api.tasks, return_exceptions=True), timeout=3)
    assert setup_api.tasks[0].cancelled()
    await setup_api.request('GET', status, expected=404)


class QRProvider:
    """Keep every QR flow pending in memory until the owner cancels it."""

    def __init__(self):
        self.calls = []

    def reply(self, url, payload):
        self.calls[-1] = urlsplit(url).path

        async def chunks(_size):
            yield json.dumps(payload).encode()

        return nullcontext(SimpleNamespace(headers={}, status=200, content=SimpleNamespace(iter_chunked=chunks)))

    def post(self, url, *, json, **kwargs):
        # Background workers translate errors into a status. Preserve an invalid
        # request in the receipt even if cancellation races that status change.
        self.calls.append('unexpected POST')
        if url == 'https://oapi.dingtalk.com/app/registration/init':
            assert set(json) == {'source'} and json['source']
            return self.reply(url, {'errcode': 0, 'nonce': 'local'})
        if url == 'https://oapi.dingtalk.com/app/registration/begin':
            assert json == {'nonce': 'local'}
            return self.reply(
                url, {'errcode': 0, 'device_code': 'test', 'verification_uri_complete': 'https://example.test/ding'}
            )
        if url == 'https://oapi.dingtalk.com/app/registration/poll':
            assert json == {'device_code': 'test'}
            return self.reply(url, {'errcode': 0, 'status': 'WAITING'})
        if url == 'https://q.qq.com/lite/poll_bind_result':
            assert json == {'task_id': 'local-qr'}
            return self.reply(url, {'retcode': 0, 'data': {'status': 0}})
        assert url == 'https://q.qq.com/lite/create_bind_task'
        assert set(json) == {'key'} and json['key']
        return self.reply(url, {'retcode': 0, 'data': {'task_id': 'local-qr'}})

    def get(self, url, **kwargs):
        self.calls.append('unexpected GET')
        if url == 'https://work.weixin.qq.com/ai/qc/generate?source=langbot&plat=0':
            return self.reply(url, {'data': {'scode': 'test', 'auth_url': 'https://example.test/work'}})
        if url == 'https://work.weixin.qq.com/ai/qc/query_result?scode=test':
            return self.reply(url, {'data': {'status': 'waiting'}})
        if url == 'https://bot.zaloplatforms.com/agent/request-login':
            assert kwargs['params'] == {}
            return self.reply(url, {'loginUrl': 'https://zalo.me/app', 'zbsk': 'fixture'})
        assert url == 'https://bot.zaloplatforms.com/agent/get-login-status'
        assert kwargs['params'] == {'zbsk': 'fixture'}
        return self.reply(url, {'error_code': 202})


@pytest.mark.parametrize(
    ('path', 'qr_fragment', 'expected_calls', 'background_poll'),
    [
        (
            '/dingtalk/create-app',
            'example.test/ding',
            ['/app/registration/init', '/app/registration/begin'],
            '/app/registration/poll',
        ),
        ('/wecombot/create-bot', 'example.test/work', ['/ai/qc/generate'], '/ai/qc/query_result'),
        ('/qqofficial/bind', 'task_id=local-qr', ['/lite/create_bind_task'], '/lite/poll_bind_result'),
        ('/zalo/login', 'zalo.me/app', ['/agent/request-login', '/agent/get-login-status'], None),
    ],
)
async def test_cancel_waiting_adapter_setup(setup_api, monkeypatch, path, qr_fragment, expected_calls, background_poll):
    peer = QRProvider()
    monkeypatch.setattr(aiohttp, 'ClientSession', lambda **kwargs: nullcontext(peer))
    monkeypatch.setattr(httpclient, 'get_session', lambda: peer)
    setup_api.ap.platform_mgr = SimpleNamespace(get_available_adapter_info_by_name=lambda name: {'name': name})
    started = await setup_api.request('POST', path)
    assert qr_fragment in started['qr_url'] and started['expire_at']
    sid = started['session_id']
    assert (await setup_api.request('GET', path + '/status/' + sid))['status'] == 'waiting'
    assert len(setup_api.tasks) == (1 if background_poll else 0)
    assert await setup_api.request('DELETE', path + '/' + sid) == {}
    await asyncio.wait_for(asyncio.gather(*setup_api.tasks), timeout=3)
    calls_at_cancel = list(peer.calls)
    await setup_api.request('GET', path + '/status/' + sid, expected=404)
    assert peer.calls == calls_at_cancel
    # Cancellation may run before or after the provider's first scheduled poll.
    # Zalo only polls on GET, so both calls above remain mandatory and unique.
    assert peer.calls[: len(expected_calls)] == expected_calls
    assert all(call == background_poll for call in peer.calls[len(expected_calls) :])
