from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import lark_oapi
import pytest
from pydantic import TypeAdapter

from langbot.pkg.api.application.api import ApplicationAPI
from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.application.platform_setup import operations
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.core.errors import TaskCapacityError
from langbot.pkg.platform.credential_setup import CredentialSetupError, _bind_session_scope, get_credential_setup


def context(**changes):
    return RequestContext(
        instance_uuid='instance-a',
        workspace=WorkspaceContext('workspace-a', 'membership-a', 'developer', frozenset({'resource.manage'})),
        placement_generation=1,
        request_id='request-a',
        auth_type='user-token',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='account-a'),
        **changes,
    )


@pytest.fixture
def ap(monkeypatch):
    @contextlib.asynccontextmanager
    async def tenant_scope(workspace):
        yield

    def create_user_task(coro, **kwargs):
        return SimpleNamespace(task=asyncio.create_task(coro))

    application = SimpleNamespace(
        task_mgr=SimpleNamespace(create_user_task=Mock(side_effect=create_user_task)),
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(return_value=SimpleNamespace(instance_uuid='instance-a'))
        ),
        persistence_mgr=SimpleNamespace(tenant_scope=tenant_scope),
    )
    monkeypatch.setattr('langbot.pkg.api.application.api.get_workspace_language', AsyncMock(return_value='en_US'))
    monkeypatch.setattr(ApplicationAPI, '_record', AsyncMock())
    return application


@pytest.mark.asyncio
async def test_catalog_covers_all_credential_flows_and_checks_permission_before_start(ap):
    api = ApplicationAPI(ap, operations=operations())
    assert len(api.operation_catalog()) == 22
    assert {op['permission'] for op in api.operation_catalog()} == {'resource.manage'}
    viewer = dataclasses.replace(
        context(), workspace=WorkspaceContext('workspace-a', 'membership-a', 'viewer', frozenset())
    )
    with pytest.raises(ApplicationAPIException) as exc:
        await api.execute('platform.setup.lark.start', viewer, {})
    assert exc.value.error.code == 'permission_denied'
    ap.task_mgr.create_user_task.assert_not_called()
    assert not hasattr(ap, 'credential_setup_service')


@pytest.mark.asyncio
async def test_setup_service_is_shared_with_transport_and_does_not_need_request_globals(ap, monkeypatch):
    release = asyncio.Event()
    completed = asyncio.Event()

    async def register(*, on_qr_code, source):
        on_qr_code({'url': 'https://example.test/qr'})
        await release.wait()
        completed.set()
        return {'client_id': 'app-a', 'client_secret': 'secret-a'}

    monkeypatch.setattr(lark_oapi, 'aregister_app', register)
    api = ApplicationAPI(ap, operations=operations())
    ctx = context()
    started = await api.execute('platform.setup.lark.start', ctx, {})
    service = get_credential_setup(ap)
    assert get_credential_setup(ap) is service
    assert await service.lark_status(started['session_id'], ctx) == {'status': 'waiting'}
    release.set()
    await completed.wait()
    result = await api.execute('platform.setup.lark.status', ctx, {'session_id': started['session_id']})
    assert result == {'status': 'success', 'app_id': 'app-a', 'app_secret': 'secret-a'}
    with pytest.raises(CredentialSetupError) as exc:
        await service.lark_status(started['session_id'], ctx)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_task_admission_error_is_preserved_as_domain_status(ap):
    ap.task_mgr.create_user_task.side_effect = TaskCapacityError('capacity exhausted')
    with pytest.raises(CredentialSetupError) as exc:
        await get_credential_setup(ap).lark_start(context())
    assert exc.value.status_code == 429
    assert 'Too many active' in str(exc.value)


@pytest.mark.asyncio
async def test_first_lark_registration_imports_the_sdk_without_blocking_the_loop(ap, tmp_path, monkeypatch):
    for name in tuple(sys.modules):
        if name.partition('.')[0] == 'lark_oapi':
            monkeypatch.delitem(sys.modules, name)
    registration = tmp_path / 'lark_oapi' / 'scene' / 'registration'
    registration.mkdir(parents=True)
    # Importing this stand-in succeeds only while the loop it sees keeps running.
    (tmp_path / 'lark_oapi' / '__init__.py').write_text(
        'import asyncio\n'
        'asyncio.run_coroutine_threadsafe(asyncio.sleep(0), asyncio.get_event_loop()).result(timeout=2)\n',
        encoding='utf-8',
    )
    (registration / 'errors.py').write_text('AppAccessDeniedError = AppExpiredError = Exception\n', encoding='utf-8')
    monkeypatch.syspath_prepend(str(tmp_path))
    ap.task_mgr.create_user_task.side_effect = TaskCapacityError('stop after the import')
    with pytest.raises(CredentialSetupError, match='Too many active'):
        await get_credential_setup(ap).lark_start(context())


@pytest.mark.asyncio
async def test_weixin_login_traces_upstream_status_changes_without_credentials(ap, monkeypatch):
    """The phone can stop a login while polling keeps answering; only the status name shows where."""
    import langbot.libs.openclaw_weixin_api.client as weixin_client

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def login(self, *, on_qrcode, on_status, **_kwargs):
            on_qrcode('data:qr', 'https://qr.test/secret-qr')
            await asyncio.sleep(0.6)  # the real client long-polls here; start returns the QR meanwhile
            for upstream in ('wait', 'wait', 'scaned', 'need_verifycode', 'need_verifycode'):
                on_status(upstream)
            raise RuntimeError('QR code login failed: max retries exceeded')

        async def close(self):
            pass

    monkeypatch.setattr(weixin_client, 'OpenClawWeixinClient', FakeClient)
    ap.logger = Mock()
    service = get_credential_setup(ap)

    started = await service.weixin_start(context())
    store = inspect.getclosurevars(service.weixin_status).nonlocals['_weixin_login_sessions']
    await store[started['session_id']]['task']
    result = await service.weixin_status(started['session_id'], context())

    assert result['status'] == 'expired'
    lines = [call.args[0] % call.args[1:] for call in ap.logger.info.call_args_list]
    prefix = f'WeChat QR login {started["session_id"][:8]}: '
    assert [line.removeprefix(prefix).rsplit(' after ', 1)[0] for line in lines] == [
        'upstream status wait',
        'upstream status scaned',
        'upstream status need_verifycode',
        'ended expired (last upstream status need_verifycode)',
    ]
    assert not any('secret-qr' in line or 'data:qr' in line for line in lines)


_CASES = [
    ('lark', '_create_app_sessions', {'app_id': 'id', 'app_secret': 'secret'}),
    (
        'weixin',
        '_weixin_login_sessions',
        {
            'qr_data_url': 'data:qr',
            'expire_at': 1.0,
            'token': 'token',
            'base_url': 'https://example.test',
            'account_id': 'id',
        },
    ),
    ('dingtalk', '_dingtalk_sessions', {'client_id': 'id', 'client_secret': 'secret'}),
    ('wecombot', '_wecombot_sessions', {'botid': 'id', 'secret': 'secret'}),
    ('qqofficial', '_qqofficial_sessions', {'appid': 'id', 'secret': 'secret', 'user_openid': 'user'}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize('platform,store_name,credentials', _CASES)
async def test_each_platform_preserves_exact_owner_scoping_and_credentials(ap, platform, store_name, credentials):
    service = get_credential_setup(ap)
    status = getattr(service, f'{platform}_status')
    cancel = getattr(service, f'{platform}_cancel')
    store = inspect.getclosurevars(status).nonlocals[store_name]
    session = {'status': 'success', 'created_at': time.time(), **credentials}
    owner = context()
    _bind_session_scope(session, owner)
    store['session-a'] = session
    foreign = dataclasses.replace(owner, principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='account-b'))
    for ctx in (
        foreign,
        dataclasses.replace(owner, placement_generation=2),
        dataclasses.replace(owner, workspace=dataclasses.replace(owner.workspace, workspace_uuid='workspace-b')),
    ):
        with pytest.raises(CredentialSetupError) as exc:
            await status('session-a', ctx)
        assert exc.value.status_code == 404
        with pytest.raises(CredentialSetupError):
            await cancel('session-a', ctx)
        assert store['session-a'] is session
    result = await status('session-a', owner)
    spec = next(op for op in operations() if op.operation_id == f'platform.setup.{platform}.status')
    assert TypeAdapter(spec.output_type).validate_python(result, strict=True) == result
    assert result == {'status': 'success', **credentials}
    assert 'session-a' not in store


@pytest.mark.asyncio
@pytest.mark.parametrize('platform,store_name,credentials', _CASES)
async def test_each_platform_cancel_stops_its_owned_task(ap, platform, store_name, credentials):
    service = get_credential_setup(ap)
    status = getattr(service, f'{platform}_status')
    store = inspect.getclosurevars(status).nonlocals[store_name]
    task = SimpleNamespace(done=Mock(return_value=False), cancel=Mock())
    session = {'status': 'waiting', 'created_at': time.time(), 'task': task, **credentials}
    _bind_session_scope(session, context())
    store['session-a'] = session
    assert await getattr(service, f'{platform}_cancel')('session-a', context()) == {}
    task.cancel.assert_called_once_with()
    assert not store


@pytest.mark.asyncio
async def test_slack_cancel_checks_ownership_before_discard(ap):
    from langbot.pkg.api.http.service.slack_setup import SlackSetupError

    ap.slack_setup_service = SimpleNamespace(
        owned=Mock(side_effect=SlackSetupError('session_not_found')), discard=Mock()
    )
    api = ApplicationAPI(ap, operations=operations())
    with pytest.raises(ApplicationAPIException) as exc:
        await api.execute('platform.setup.slack.cancel', context(), {'session_id': 'foreign-session'})
    assert exc.value.error.status_code == 404
    ap.slack_setup_service.discard.assert_not_called()


@pytest.mark.asyncio
async def test_zalo_qr_cloud_permissions_and_one_time_delivery(ap, monkeypatch):
    from langbot.pkg.platform.adapters.zalo import login

    snapshot = SimpleNamespace(features={}, entitlement_revision=1)
    ap.deployment = SimpleNamespace(mode='cloud')
    ap.entitlement_resolver = SimpleNamespace(resolve=AsyncMock(return_value=snapshot))
    ap.platform_mgr = SimpleNamespace(get_available_adapter_info_by_name=Mock(return_value={'name': 'zalo-omni'}))
    api = ApplicationAPI(ap, operations=operations())
    owner = context()
    request = AsyncMock(
        side_effect=[
            {'ok': True, 'result': {'loginUrl': 'https://zalo.me/app', 'zbsk': 'poll-key'}},
            {'ok': False, 'error_code': 202},
            {'ok': True, 'result': {'isLogin': True, 'botToken': '123:example', 'ownerId': 'private'}},
        ]
    )
    monkeypatch.setattr(login, '_request', request)
    start = 'platform.setup.zalo.start'
    status = 'platform.setup.zalo.status'
    assert all(
        op['exposure'] == 'none' for op in api.operation_catalog() if op['id'].startswith('platform.setup.zalo.')
    )
    for platform in ['zalo', 'zalo-eba', 'zalo-omni']:
        snapshot.features = {'platform.' + platform: False}
        with pytest.raises(ApplicationAPIException) as exc:
            await api.execute(start, owner, {})
        assert exc.value.error.status_code == 403
    request.assert_not_awaited()
    snapshot.features = {}
    result = await api.execute(start, owner, {})
    assert result['qr_url'] == 'https://zalo.me/app' and 'poll-key' not in str(result)
    params = {'session_id': result['session_id']}
    for other in [
        dataclasses.replace(owner, principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='b')),
        dataclasses.replace(owner, placement_generation=2),
        dataclasses.replace(owner, workspace=dataclasses.replace(owner.workspace, workspace_uuid='other')),
    ]:
        for op in [status, 'platform.setup.zalo.cancel']:
            with pytest.raises(ApplicationAPIException) as exc:
                await api.execute(op, other, params)
            assert exc.value.error.status_code == 404
    snapshot.features = {'platform.zalo': False}
    with pytest.raises(ApplicationAPIException) as exc:
        await api.execute(status, owner, params)
    assert exc.value.error.status_code == 403
    snapshot.features = {}
    assert await api.execute(status, owner, params) == {'status': 'waiting'}
    assert await api.execute(status, owner, params) == {'status': 'success', 'token': '123:example'}
    with pytest.raises(ApplicationAPIException) as exc:
        await api.execute(status, owner, params)
    assert exc.value.error.status_code == 404
    request.assert_awaited_with('get-login-status', zbsk='poll-key')


@pytest.mark.asyncio
async def test_zalo_cancel_during_poll_and_expiry(ap, monkeypatch):
    from langbot.pkg.platform.adapters.zalo import login

    service = get_credential_setup(ap)
    owner = context()
    monkeypatch.setattr(login, 'start', AsyncMock(return_value=('https://zalo.me/app', 'key')))
    entered, release = asyncio.Event(), asyncio.Event()

    async def poll(secret):
        entered.set()
        await release.wait()
        return {'status': 'success', 'token': 'private'}

    monkeypatch.setattr(login, 'poll', poll)
    sid = (await service.zalo_start(owner))['session_id']
    pending = asyncio.create_task(service.zalo_status(sid, owner))
    await entered.wait()
    assert await service.zalo_status(sid, owner) == {'status': 'waiting'}
    await service.zalo_cancel(sid, owner)
    release.set()
    with pytest.raises(CredentialSetupError):
        await pending
    sid = (await service.zalo_start(owner))['session_id']
    monkeypatch.setattr(login, 'TTL', -1)
    assert await service.zalo_status(sid, owner) == {'status': 'expired'}


@pytest.mark.asyncio
async def test_zalo_login_rejects_untrusted_qr_and_expired_session(monkeypatch):
    from langbot.pkg.platform.adapters.zalo import login

    monkeypatch.setattr(
        login,
        '_request',
        AsyncMock(
            side_effect=[
                {'loginUrl': 'https://zalo.me.invalid.example/app', 'zbsk': 'key'},
                {'error_code': 498},
                {'isLogin': True, 'botToken': '123:test'},
            ]
        ),
    )
    with pytest.raises(login.LoginError):
        await login.start()
    assert await login.poll('key') == {'status': 'expired'}
    assert await login.poll('key') == {'status': 'success', 'token': '123:test'}


@pytest.mark.asyncio
async def test_weixin_login_waits_for_the_phone_verify_code(ap, monkeypatch):
    """WeChat may show a number on the phone; the login waits for it and retries on a wrong one."""
    import langbot.libs.openclaw_weixin_api.client as weixin_client
    from langbot.libs.openclaw_weixin_api.types import LoginResult

    seen_codes = []

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def login(self, *, on_qrcode, on_verify_code, **_kwargs):
            on_qrcode('data:qr', 'https://qr.test/qr')
            seen_codes.append(await on_verify_code(False))
            seen_codes.append(await on_verify_code(True))
            return LoginResult(token='token-a', base_url='https://ilink.test', account_id='bot-a')

        async def close(self):
            pass

    monkeypatch.setattr(weixin_client, 'OpenClawWeixinClient', FakeClient)
    ap.logger = Mock()
    service = get_credential_setup(ap)
    api = ApplicationAPI(ap, operations=operations())
    ctx = context()

    started = await service.weixin_start(ctx)
    sid = started['session_id']
    store = inspect.getclosurevars(service.weixin_status).nonlocals['_weixin_login_sessions']

    async def wait_status(expected):
        for _ in range(100):
            if store[sid]['status'] == expected:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(store[sid]['status'])

    await wait_status('need_verify_code')
    assert await service.weixin_status(sid, ctx) == {
        'status': 'need_verify_code',
        'qr_data_url': 'data:qr',
        'expire_at': store[sid]['expire_at'],
        'verify_code_retry': False,
    }
    for bad in ('', ' ', '12a4', '1' * 13):
        with pytest.raises(CredentialSetupError) as exc:
            await service.weixin_verify(sid, bad, ctx)
        assert exc.value.status_code == 400
    foreign = dataclasses.replace(ctx, principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='account-b'))
    with pytest.raises(CredentialSetupError) as exc:
        await service.weixin_verify(sid, '1234', foreign)
    assert exc.value.status_code == 404

    assert await service.weixin_verify(sid, ' 1234 ', ctx) == {'status': 'verifying'}
    with pytest.raises(CredentialSetupError) as exc:
        await service.weixin_verify(sid, '1234', ctx)
    assert exc.value.status_code == 409

    await wait_status('need_verify_code')
    assert (await service.weixin_status(sid, ctx))['verify_code_retry'] is True
    await api.execute('platform.setup.weixin.verify', ctx, {'session_id': sid, 'verify_code': '5678'})

    await store[sid]['task']
    result = await service.weixin_status(sid, ctx)
    assert result['status'] == 'success'
    assert result['token'] == 'token-a'
    assert seen_codes == ['1234', '5678']


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['blocked', 'required'])
async def test_weixin_login_reports_verify_code_failures_as_codes(ap, monkeypatch, reason):
    import langbot.libs.openclaw_weixin_api.client as weixin_client
    from langbot.libs.openclaw_weixin_api.types import VerifyCodeError

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def login(self, *, on_qrcode, **_kwargs):
            on_qrcode('data:qr', 'https://qr.test/qr')
            await asyncio.sleep(0.6)
            raise VerifyCodeError('stopped', reason=reason)

        async def close(self):
            pass

    monkeypatch.setattr(weixin_client, 'OpenClawWeixinClient', FakeClient)
    ap.logger = Mock()
    service = get_credential_setup(ap)
    started = await service.weixin_start(context())
    store = inspect.getclosurevars(service.weixin_status).nonlocals['_weixin_login_sessions']
    await store[started['session_id']]['task']
    result = await service.weixin_status(started['session_id'], context())
    assert result['status'] == 'error'
    assert result['error'] == f'verify_code_{reason}'
