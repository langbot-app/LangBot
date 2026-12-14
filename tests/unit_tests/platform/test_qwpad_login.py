from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.platform.adapters.qwpad import login as signin

TOKEN = 'wxa_synthetic_only'
PNG = 'iVBORw0KGgo='


def login(responses):
    user = signin.QWPadLogin()
    user._request = AsyncMock(side_effect=responses)
    return user


def context(workspace='w', account='a'):
    return RequestContext(
        instance_uuid='i',
        placement_generation=1,
        request_id='r',
        auth_type='user-token',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid=account),
        workspace=WorkspaceContext(workspace, 'm', 'owner', frozenset()),
    )


async def call(user, endpoint, *, request_context=None, **data):
    return await user.execute(endpoint.removeprefix('/'), data, request_context or context())


@pytest.mark.parametrize(
    'device,path', [(None, '/token/login/start'), ('pad', '/token/login/start'), ('mac', '/token/login/mac')]
)
async def test_login_progress_and_receipt(device, path):
    s = login(
        [
            {'status': 'created'},
            {'status': 'waiting_scan', 'loginQrcodeBase64Data': PNG, 'raw': TOKEN},
            {'loginQrcodeStatus': 1},
            {'ok': True, 'status': 'submitted'},
            {'status': 'pending_login', 'loginQrcodeStatus': 2},
            {'status': 'enabled'},
            {'errorCode': 0, 'userOnlineStatus': 0, 'userId': '18'},
            {'status': 'enabled'},
            {'errorCode': 0, 'userOnlineStatus': 2, 'userId': '18'},
        ],
    )
    selection = {'device': device} if device else {}
    start = await call(s, '/start', token=TOKEN, **selection)
    assert start['status'] == 'scan'
    assert start['qr'] == 'data:image/png;base64,' + PNG
    assert TOKEN not in str(start) and TOKEN not in repr(s._attempts)
    assert s._request.await_args_list[1].args[0] == path
    assert s._request.await_args_list[1].args[2] == {}
    handle = start['session']
    duplicate = await call(s, '/start', token=TOKEN, **selection)
    assert duplicate['session'] == handle and s._request.await_count == 2
    with pytest.raises(signin.LoginError):
        await call(s, '/status', session=handle, request_context=context('different'))
    with pytest.raises(signin.LoginError):
        await call(s, '/cancel', session=handle, request_context=context(account='other'))
    with pytest.raises(signin.LoginError):
        await call(s, '/verify', session=handle, code='654321')
    scanned = await call(s, '/status', session=handle)
    assert scanned['status'] == 'confirmation' and not scanned['qr']
    with pytest.raises(signin.LoginError):
        await call(s, '/verify', session=handle, code='abcd12')
    submitted = await call(s, '/verify', session=handle, code='654321')
    assert submitted['status'] == 'pending'
    assert s._request.await_args.args[0] == '/token/login/verify'
    assert s._request.await_args.args[2] == {'code': '654321'}
    for expected in ['binding', 'binding', 'online']:
        response = await call(s, '/status', session=handle)
        assert response['status'] == expected
    assert response['account'] == {'status': 'online', 'user_id': '18', 'name': '', 'company': ''}
    assert (await call(s, '/cancel', session=handle))['status'] == 'cancelled'
    with pytest.raises(signin.LoginError):
        await call(s, '/status', session=handle)


async def test_timeout_poll_and_secondary():
    s = login(
        [
            {'status': 'created'},
            signin.Uncertain('not confirmed'),
            {'loginQrcodeStatus': 10},
            {'qrcodeBase64Data': PNG, 'verificationUrl': 'https://example.invalid'},
            {'loginStage': 'expired'},
        ],
    )
    with pytest.raises(signin.LoginError, match='wxa_'):
        await call(s, '/start', token='wxm_synthetic_abc', device='pad')
    s._request.assert_not_awaited()
    start = await call(s, '/start', token=TOKEN, device='pad')
    handle = start['session']
    assert start['status'] == 'pending'
    assert (await call(s, '/status', session=handle))['status'] == 'verification'
    second = await call(s, '/secondary', session=handle)
    assert second['verification_qr'].startswith('data:image/png;')
    assert 'example.invalid' not in str(second)
    expired = await call(s, '/status', session=handle)
    assert expired['status'] == 'expired' and not expired['verification_qr']


async def test_online_session_not_replaced():
    s = login(
        [
            {'status': 'enabled'},
            {'errorCode': 0, 'userOnlineStatus': 2, 'userId': '18'},
        ],
    )
    result = await call(s, '/start', token=TOKEN, device='mac')
    assert result['status'] == 'online'
    assert [arg.args[0] for arg in s._request.await_args_list] == [
        '/token/login/status',
        '/user/getLoginStatus',
    ]


def test_image_only_qr():
    assert signin.qr_image('PHN2Zy8+') is None
    assert signin.qr_image('<img src="">') is None


@pytest.mark.parametrize(
    'error_code,native_status,expected',
    [(0, 2, 'online'), (0, 0, 'offline'), (0, None, 'unknown'), (15, 2, 'unknown')],
)
async def test_account_checks_live_status_without_starting_login(error_code, native_status, expected):
    user_id = '17353694689710555423'
    s = login(
        [
            {
                'errorCode': error_code,
                'userOnlineStatus': native_status,
                'userId': user_id,
                'nickname': '测试员工',
                'corpName': '测试企业',
                'email': 'private@example.test',
            }
        ]
    )
    account = await call(s, '/account', token=TOKEN)
    assert account == {
        'status': expected,
        'user_id': user_id if error_code == 0 else '',
        'name': '测试员工' if error_code == 0 else '',
        'company': '测试企业' if error_code == 0 else '',
    }
    s._request.assert_awaited_once_with('/user/getLoginStatus', TOKEN)
    assert not s._attempts


async def test_account_keeps_binding_metadata_when_live_status_is_unavailable():
    s = login(
        [
            signin.Uncertain('gateway unavailable', http_status=502),
            {'status': 'enabled', 'account': {'nickname': '测试员工', 'alias': '测试别名', 'lastActiveAt': 123}},
        ]
    )
    result = await call(s, '/account', token=TOKEN)
    assert result == {
        'status': 'unknown',
        'bound': True,
        'user_id': '',
        'name': '测试员工',
        'company': '',
        'alias': '测试别名',
        'upstream_http_status': 502,
    }
    assert [call.args[0] for call in s._request.await_args_list] == ['/user/getLoginStatus', '/token/login/status']
    assert not s._attempts


async def test_bound_session_with_gateway_error_does_not_request_new_qr():
    binding = {'status': 'enabled', 'account': {'nickname': '测试员工'}}
    s = login(
        [
            binding,
            signin.Uncertain('gateway unavailable', http_status=502),
            binding,
            {'errorCode': 0, 'userOnlineStatus': 2, 'userId': '18'},
        ]
    )
    start = await call(s, '/start', token=TOKEN)
    assert start['status'] == 'binding'
    assert start['account']['name'] == '测试员工'
    assert start['account']['bound'] is True
    assert s._request.await_count == 2
    status = await call(s, '/status', session=start['session'])
    assert status['status'] == 'online'
    assert status['account']['user_id'] == '18'


@pytest.mark.parametrize('protocol', ['http', 'socks5'])
async def test_proxy_sent_only_when_starting_login(protocol):
    s = login(
        [
            {'status': 'created'},
            {'status': 'waiting_scan', 'loginQrcodeBase64Data': PNG},
            {'loginQrcodeStatus': 1},
        ]
    )
    proxy = {
        'type': protocol,
        'host': '192.0.2.40',
        'port': 1080,
        'username': 'synthetic-user',
        'password': 'synthetic-proxy-password',
    }
    start = await call(s, '/start', token=TOKEN, proxy=proxy)
    assert s._request.await_args_list[1].args[2] == {
        'proxyType': protocol,
        'ip': '192.0.2.40',
        'port': 1080,
        'userName': 'synthetic-user',
        'passward': 'synthetic-proxy-password',
    }
    assert proxy['password'] not in repr(start)
    assert proxy['password'] not in repr(s._attempts)
    duplicate = await call(s, '/start', token=TOKEN, proxy=proxy)
    assert duplicate['session'] == start['session'] and s._request.await_count == 2
    with pytest.raises(signin.LoginError) as conflict:
        await call(s, '/start', token=TOKEN, proxy={**proxy, 'port': 8080})
    assert conflict.value.code == 'login_in_progress'
    await call(s, '/status', session=start['session'])
    assert s._request.await_args.args[0] == '/token/login/status'
    assert len(s._request.await_args.args) == 2


@pytest.mark.parametrize(
    'change',
    [{'port': 0}, {'port': 65536}, {'type': 'ftp'}, {'host': 'https://proxy.test'}, {'password': 'without-username'}],
)
async def test_invalid_proxy_fails_before_request(change):
    s = login([])
    proxy = {'type': 'http', 'host': '192.0.2.40', 'port': 8080, **change}
    with pytest.raises(signin.LoginError) as invalid:
        await call(s, '/start', token=TOKEN, proxy=proxy)
    assert invalid.value.code == 'invalid_proxy'
    s._request.assert_not_awaited()
