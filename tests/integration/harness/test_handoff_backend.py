"""Backend-only coverage for the TOTP browser handoff state machine.

``test_handoff_browser.py`` drives the real UI and needs a built Harness Web
bundle. These cases exercise the same Core paths without a browser, so the
handoff has runnable coverage where the private web build is unavailable.
"""

import asyncio
import base64
import hmac
import json
import os
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from quart import Quart
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.controller.groups.harness import HarnessRouterGroup
from langbot.pkg.api.http.service import totp
from langbot.pkg.entity.persistence.harness_instance_key import HarnessInstanceKey, HarnessKeyAck
from langbot.pkg.entity.persistence.harness_oauth import HarnessDevice, HarnessHandoff, HarnessOAuthGrant
from langbot.pkg.entity.persistence.harness_registration import HarnessBinding, HarnessRegistrationLink
from langbot.pkg.entity.persistence.harness_space import HarnessSpaceAttempt
from langbot.pkg.entity.persistence.totp import TotpCredential, TotpRecoveryCode
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState, WorkspaceMembership
from langbot.pkg.harness.binding import HarnessBindings
from langbot.pkg.harness import wiring
from langbot.pkg.harness.auth import _oauth_context
from langbot.pkg.harness.crypto.suite import INFO, derive, open_, seal
from langbot.pkg.harness.crypto.transport import hs1_transcript
from langbot.pkg.harness.handoff import HandoffRequired, HarnessHandoffs
from langbot.pkg.harness.oauth import HarnessOAuthService
from langbot.pkg.harness.rpc import HarnessRpc
from langbot.pkg.persistence.tenant_uow import TenantUnitOfWork
from langbot.pkg.utils import constants
from langbot.pkg.workspace.errors import WorkspaceNotFoundError

from test_http_rpc import application

MODELS = (
    User,
    Workspace,
    WorkspaceExecutionState,
    WorkspaceMembership,
    TotpCredential,
    TotpRecoveryCode,
    HarnessRegistrationLink,
    HarnessBinding,
    HarnessInstanceKey,
    HarnessKeyAck,
    HarnessDevice,
    HarnessOAuthGrant,
    HarnessHandoff,
    HarnessSpaceAttempt,
)


async def _setup(tmp_path, monkeypatch):
    """One enrolled-instance account, two devices, and a TOTP credential."""
    monkeypatch.setattr(constants, 'instance_id', 'handoff-unit-instance')
    # HARNESS_TEST_POSTGRES_URL runs these against a real server in a disposable
    # schema; without it they stay on SQLite.
    postgres = os.getenv('HARNESS_TEST_POSTGRES_URL')
    if postgres:
        assert sa.make_url(postgres).drivername == 'postgresql+asyncpg'
        schema = f'harness_handoff_{uuid.uuid4().hex}'
        engine = create_async_engine(postgres, connect_args={'server_settings': {'search_path': schema}})
        async with engine.begin() as conn:
            await conn.execute(sa.text(f'CREATE SCHEMA IF NOT EXISTS {schema}'))
    else:
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "handoff.db"}')
    ap = application(engine, 'https://127.0.0.1:5399', secrets.token_hex(32))
    ap.totp_service = totp.TotpService(ap)
    async with engine.begin() as conn:
        for model in MODELS:
            await conn.run_sync(model.__table__.create)

    email, password = 'handoff@example.test', secrets.token_urlsafe(32)
    account = await ap.user_service.create_initial_account(email, password)
    ap.test_password = password
    workspace = await ap.workspace_service.get_singleton_workspace()
    await ap.totp_service.begin_enrollment(account.uuid, email)
    credential = await ap.totp_service.get_credential(account.uuid)
    secret = ap.totp_service._decrypt_secret(credential.secret_ciphertext, credential.key_version).decode()
    key = totp._decode_secret(secret)
    await ap.totp_service.confirm_enrollment(account.uuid, totp._hotp(key, totp._totp_counter(30) - 1, 6))

    bindings = HarnessBindings(ap)
    issuer = type('Issuer', (), {'workspace_uuid': workspace.uuid, 'account_uuid': account.uuid})()
    service = HarnessOAuthService(ap)
    devices = []
    # Each enrollment token is single use, so every device needs its own link.
    for index in range(2):
        link = await bindings.issue(issuer, label='Local instance', preferred_auth='local')
        enrollment = await bindings.redeem(_link_token(link))
        enrolled = await service.register_device(
            link['id'],
            enrollment['enrollment_token'],
            {
                'device_kid': f'kid-{index}',
                'x25519_pub': 'A' * 43 + '=',
                'ed25519_pub': 'B' * 43 + '=',
                'platform': 'test',
            },
        )
        devices.append({**enrolled, 'binding_id': link['id']})
    return ap, engine, account, workspace, credential, key, service, devices, await _serving_kid(engine)


async def _serving_kid(engine):
    """The instance key kid currently serving this instance."""
    async with engine.connect() as conn:
        from langbot.pkg.harness.binding import _KEY

        return await conn.scalar(sa.select(_KEY.c.kid).limit(1))


def _link_token(link):
    """The enrollment token rides in the URL fragment as base64url JSON."""
    fragment = link['url'].split('#', 1)[1]
    padded = fragment + '=' * (-len(fragment) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))['token']


def _code(key):
    return totp._hotp(key, totp._totp_counter(30), 6)


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['success', 'expired', 'membership_removed', 'no_membership'])
async def test_direct_password_enrollment(tmp_path, monkeypatch, outcome):
    ap, engine, account, workspace, _, key, service, devices, _ = await _setup(tmp_path, monkeypatch)
    try:
        app = Quart(__name__)
        await HarnessRouterGroup(ap, app).initialize()
        client = app.test_client()
        path = '/api/v1/harness/instance/password-enrollment'
        static = x25519.X25519PrivateKey.generate()
        signing = ed25519.Ed25519PrivateKey.generate()
        payload = {
            'instance_uuid': constants.instance_id,
            'email': account.user,
            'password': ap.test_password,
            'device_kid': 'direct-device',
            'x25519_pub': base64.b64encode(static.public_key().public_bytes_raw()).decode(),
            'ed25519_pub': base64.b64encode(signing.public_key().public_bytes_raw()).decode(),
        }
        assert (await client.post(path, json=payload)).status_code == 404
        wrong = await client.post(path, scheme='https', json={**payload, 'instance_uuid': 'other-instance'})
        assert (wrong.status_code, (await wrong.get_json())['code']) == (409, 'invalid_instance')
        missing = await client.post(path, scheme='https', json=payload)
        assert (missing.status_code, (await missing.get_json())['code']) == (401, 'totp_required')
        if outcome == 'no_membership':
            async with engine.begin() as conn:
                await conn.execute(
                    sa.delete(WorkspaceMembership).where(WorkspaceMembership.account_uuid == account.uuid)
                )
        response = await client.post(path, scheme='https', json={**payload, 'totp_code': _code(key)})
        assert response.status_code == 200
        assert response.headers['Cache-Control'] == 'no-store'
        data = (await response.get_json())['data']
        if outcome == 'no_membership':
            assert data == {'workspaces': []}
            return
        binding_id, kid = data['harness_id'], data['kid']
        assert [item['uuid'] for item in data['workspaces']] == [workspace.uuid]
        assert 'access_token' not in data and 'refresh_token' not in data
        device = await service.lookup_device(binding_id, payload['device_kid'])
        rpc = HarnessRpc(ap)

        async def select(device_id=device['id'], target=workspace.uuid):
            return await rpc._dispatch(
                binding_id,
                device_id,
                {
                    'method': 'oauth.first_workspace',
                    'params': {'workspace_uuid': target},
                },
                kid=kid,
            )

        for bad_device in (str(uuid.uuid4()), devices[0]['device_id']):
            with pytest.raises(ValueError, match='^invalid_grant$'):
                await select(bad_device)
        with pytest.raises(ValueError, match='^workspace_forbidden$'):
            await select(target=str(uuid.uuid4()))

        async with engine.begin() as conn:
            if outcome == 'expired':
                await conn.execute(
                    sa.update(HarnessRegistrationLink)
                    .where(
                        HarnessRegistrationLink.id == binding_id,
                    )
                    .values(expires_at=int(time.time()))
                )
            elif outcome == 'membership_removed':
                await conn.execute(
                    sa.delete(WorkspaceMembership).where(WorkspaceMembership.account_uuid == account.uuid)
                )
        if outcome == 'expired':
            assert await service.lookup_device(binding_id, payload['device_kid']) is None
            with pytest.raises(ValueError, match='^invalid_grant$'):
                await select()
        elif outcome == 'membership_removed':
            with pytest.raises(ValueError, match='^workspace_forbidden$'):
                await select()
        else:
            await wiring.install(ap)
            first, second = await asyncio.gather(
                *(
                    _select_over_hts1(client, data, payload['device_kid'], static, signing, workspace.uuid)
                    for _ in range(2)
                )
            )
            accepted, denied = (first, second) if first['ok'] else (second, first)
            assert accepted['ok'] and not denied['ok'] and denied['error']['code'] == 'invalid_grant'
            tokens = accepted['result']
            assert tokens['access_token'] and tokens['refresh_token']
            assert tokens['workspace_uuid'] == workspace.uuid
            ctx, _ = await _oauth_context(ap, tokens['access_token'], device_id=device['id'], binding_id=binding_id)
            assert ctx.account_uuid == account.uuid
            for wrong_token in (tokens['refresh_token'], await ap.user_service.generate_jwt_token(account)):
                with pytest.raises(ValueError, match='^invalid_harness_access_token$'):
                    await _oauth_context(ap, wrong_token)
            with pytest.raises(ValueError, match='^invalid_harness_access_token$'):
                await _oauth_context(ap, tokens['access_token'], device_id=devices[0]['device_id'])
        async with engine.connect() as conn:
            assert await conn.scalar(sa.select(sa.func.count()).select_from(HarnessOAuthGrant)) == (
                outcome == 'success'
            )
    finally:
        await engine.dispose()


async def _select_over_hts1(client, data, device_kid, static, signing, workspace_uuid):
    def b64(value):
        return base64.b64encode(value).decode()

    selector = {'v': 1, 'harness_id': data['harness_id'], 'device_kid': device_kid, 'pinned_kid': data['kid']}
    handshake = await client.post('/api/v1/harness/rpc/handshake', scheme='https', json=selector)
    assert handshake.status_code == 200
    hs1 = (await handshake.get_json())['hs1']
    first = hs1_transcript(hs1['v'], hs1['kid'], hs1['ts'], hs1['nonce_s'], hs1['e_h'])
    server_signing = ed25519.Ed25519PublicKey.from_public_bytes(base64.b64decode(data['pub_ed25519']))
    server_signing.verify(base64.b64decode(hs1['sig_h']), first)
    server_static = x25519.X25519PublicKey.from_public_bytes(base64.b64decode(data['pub_x25519']))
    server_ephemeral = x25519.X25519PublicKey.from_public_bytes(base64.b64decode(hs1['e_h']))
    ephemeral = x25519.X25519PrivateKey.generate()
    ec = b64(ephemeral.public_key().public_bytes_raw())
    transcript = first + b'\n' + ec.encode()
    ikm = ephemeral.exchange(server_ephemeral) + ephemeral.exchange(server_static) + static.exchange(server_ephemeral)
    c2h, h2c, confirm = derive(ikm, data['kid'], transcript)
    request = {
        'v': 1,
        'id': uuid.uuid4().hex,
        'method': 'oauth.first_workspace',
        'params': {'workspace_uuid': workspace_uuid},
    }
    response = await client.post(
        '/api/v1/harness/rpc',
        scheme='https',
        json={
            **selector,
            'nonce_s': hs1['nonce_s'],
            'hs2': {
                'v': 1,
                'e_c': ec,
                'sig_c': b64(signing.sign(b'HTS1/HS2\n' + transcript)),
                'confirm': b64(hmac.digest(confirm, INFO + transcript, 'sha256')),
            },
            'frame': {
                'v': 1,
                'kid': data['kid'],
                'kind': 'rpc',
                'seq': '0',
                'box': b64(seal(c2h, 0, json.dumps(request).encode())),
            },
        },
    )
    assert response.status_code == 200
    reply = json.loads(open_(h2c, 0, base64.b64decode((await response.get_json())['frame']['box'])))
    assert reply['id'] == request['id']
    return reply


@pytest.mark.asyncio
async def test_space_harness_attempt_is_stateful_one_time_and_device_bound(tmp_path, monkeypatch):
    from langbot.pkg.harness.space import HarnessSpace, STATE_PREFIX

    ap, engine, account, workspace, _, _, _, _, _ = await _setup(tmp_path, monkeypatch)
    try:
        # A locally authenticated Space principal is required; email alone is not a link.
        async with engine.begin() as conn:
            await conn.execute(
                sa.update(User).where(User.uuid == account.uuid).values(space_account_uuid='space-subject-1')
            )
        service = HarnessSpace(ap, HarnessBindings(ap))
        device = ed25519.Ed25519PrivateKey.generate()
        payload = {
            'instance_uuid': constants.instance_id,
            'device_kid': 'space-browser-device',
            'x25519_pub': base64.b64encode(x25519.X25519PrivateKey.generate().public_key().public_bytes_raw()).decode(),
            'ed25519_pub': base64.b64encode(device.public_key().public_bytes_raw()).decode(),
        }
        attempt = await service.start(payload)
        with pytest.raises(ValueError, match='^invalid_instance$'):
            await service.start({**payload, 'instance_uuid': 'spoofed'})
        browser_url, cookie = await service.launch(attempt['browser_url'].split('launch=', 1)[1])
        assert browser_url.startswith('https://space.langbot.app/auth/authorize?')
        assert 'code_contract=redirect-v1' in browser_url and STATE_PREFIX in browser_url
        state = browser_url.split('state=', 1)[1].split('&', 1)[0]
        from urllib.parse import unquote

        state = unquote(state)
        calls = []

        async def exchange(code):
            calls.append(code)
            return 'space-subject-1', None

        service._exchange = exchange
        with pytest.raises(ValueError, match='^invalid_space_attempt$'):
            await service.complete(state=state, cookie='wrong-cookie', code='v4_' + 'a' * 64)
        await service.complete(state=state, cookie=cookie, code='v4_' + 'a' * 64)
        assert calls == ['v4_' + 'a' * 64]
        result = await service.poll(attempt['attempt_id'], attempt['poll_token'])
        assert result['status'] == 'approved'
        assert [item['uuid'] for item in result['workspaces']] == [workspace.uuid]
        assert await service.poll(attempt['attempt_id'], attempt['poll_token']) == result
        with pytest.raises(ValueError, match='^invalid_space_attempt$'):
            await service.complete(state=state, cookie=cookie, code='v4_' + 'b' * 64)
        with pytest.raises(ValueError, match='^invalid_space_attempt$'):
            await service.poll(attempt['attempt_id'], 'A' * 43)
        async with engine.connect() as conn:
            link = (
                (
                    await conn.execute(
                        sa.select(HarnessRegistrationLink).where(
                            HarnessRegistrationLink.preferred_auth == 'direct_space',
                        )
                    )
                )
                .mappings()
                .one()
            )
            assert link['token_hash'] == __import__('hashlib').sha256(f'consumed:{link["id"]}'.encode()).hexdigest()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cloud_space_grant_requires_the_bound_projected_membership(tmp_path, monkeypatch):
    from langbot.pkg.harness.space import HarnessSpace
    from langbot.pkg.utils import httpclient

    ap, engine, account, workspace, *_ = await _setup(tmp_path, monkeypatch)
    try:
        ap.deployment = SimpleNamespace(mode='cloud', multi_workspace_enabled=True)
        ap.persistence_mgr.tenant_uow = lambda target: TenantUnitOfWork(engine, target)
        member = SimpleNamespace(
            account_uuid=account.uuid, account_status='active', membership_status='active', role='owner'
        )
        reconciled = []

        async def reconcile(targets):
            reconciled.append(targets)
            assert targets == (workspace.uuid,)
            return (SimpleNamespace(uuid=workspace.uuid, status='active', members=(member,)),)

        ap.directory_projection_service = SimpleNamespace(
            instance_uuid=constants.instance_id,
            require_ready=lambda: None,
            reconcile_workspaces=reconcile,
        )
        async with engine.begin() as conn:
            await conn.execute(sa.update(User).values(source='cloud_projection', space_account_uuid=account.uuid))
            await conn.execute(sa.update(Workspace).values(source='cloud_projection'))
            await conn.execute(sa.update(WorkspaceMembership).values(source='cloud_projection'))
            await conn.execute(sa.update(WorkspaceExecutionState).values(source='cloud'))

        bindings = HarnessBindings(ap)
        assert bindings.instance_metadata()['kind'] == 'cloud'
        assert bindings.space_enabled and not bindings.instance_metadata()['capabilities']['password_authorization']
        service = HarnessSpace(ap, bindings)
        payload = {
            'instance_uuid': constants.instance_id,
            'device_kid': 'cloud-browser-device',
            'x25519_pub': base64.b64encode(x25519.X25519PrivateKey.generate().public_key().public_bytes_raw()).decode(),
            'ed25519_pub': base64.b64encode(
                ed25519.Ed25519PrivateKey.generate().public_key().public_bytes_raw()
            ).decode(),
        }

        @asynccontextmanager
        async def exchange(url, *, json, allow_redirects, timeout):
            assert url == 'https://space.langbot.app/api/v1/accounts/oauth/token'
            assert not allow_redirects and timeout.total == 10
            assert json == {
                'code': 'v4_' + 'a' * 64,
                'redirect_uri': f'{bindings.base_url}/auth/space/callback',
                'instance_id': constants.instance_id,
                'workspace_uuids': [],
                'workspace_created_ats': {},
            }
            yield SimpleNamespace(
                status=200,
                data={
                    'access_token': 'space-bearer',
                    'cloud_workspace_uuid': workspace.uuid,
                },
            )

        @asynccontextmanager
        async def profile(url, *, headers, allow_redirects, timeout):
            assert url == 'https://space.langbot.app/api/v1/accounts/me'
            assert not allow_redirects and timeout.total == 10
            assert headers == {'Authorization': 'Bearer space-bearer'}
            yield SimpleNamespace(status=200, data={'account': {'uuid': account.uuid}})

        async def read_response(response):
            return {'code': 0, 'data': response.data}

        monkeypatch.setattr(httpclient, 'get_session', lambda: SimpleNamespace(post=exchange, get=profile))
        monkeypatch.setattr(httpclient, 'read_json_limited', read_response)

        async def launch():
            attempt = await service.start(payload)
            url, cookie = await service.launch(parse_qs(urlsplit(attempt['browser_url']).query)['launch'][0])
            return attempt, parse_qs(urlsplit(url).query)['state'][0], cookie

        attempt, state, cookie = await launch()
        code = 'v4_' + 'a' * 64
        await service.complete(state=state, cookie=cookie, code=code)
        _, replay_state, replay_cookie = await launch()
        with pytest.raises(ValueError, match='^invalid_space_attempt$'):
            await service.complete(state=replay_state, cookie=replay_cookie, code=code)
        result = await service.poll(attempt['attempt_id'], attempt['poll_token'])
        assert result['status'] == 'approved'
        assert [item['uuid'] for item in result['workspaces']] == [workspace.uuid]
        assert 'access_token' not in result and 'refresh_token' not in result

        oauth = HarnessOAuthService(ap)
        binding = result['harness_id']
        device = await oauth.lookup_device(binding, payload['device_kid'])

        async def select(target=workspace.uuid):
            return await oauth.select_first_workspace(binding, device['id'], target, kid=result['kid'])

        with pytest.raises(ValueError, match='workspace_forbidden'):
            await select(str(uuid.uuid4()))
        assert reconciled == [(workspace.uuid,)]
        member.membership_status = 'removed'
        with pytest.raises(ValueError, match='workspace_forbidden'):
            await select()
        member.membership_status = 'active'
        tokens = await select()
        with pytest.raises(ValueError):
            await select()
        # Management ownership is neither an access-token nor a refresh selector.
        issuer = str(uuid.uuid4())
        async with engine.begin() as conn:
            await conn.execute(
                sa.update(HarnessBinding)
                .where(HarnessBinding.id == binding)
                .values(
                    issuer_workspace_uuid=issuer,
                )
            )
        assert (await _oauth_context(ap, tokens['access_token'], workspace.uuid))[0].account_uuid == account.uuid
        with pytest.raises(ValueError, match='workspace_forbidden'):
            await _oauth_context(ap, tokens['access_token'], issuer)

        async def refresh(token):
            return await oauth.refresh_grant(token, binding_id=binding, device_id=device['id'])

        rotated = await refresh(tokens['refresh_token'])
        assert rotated['refresh_token'] != tokens['refresh_token']
        member.membership_status = 'removed'
        with pytest.raises(ValueError, match='workspace_forbidden'):
            await refresh(rotated['refresh_token'])
        member.membership_status = 'active'
        member.account_status = 'disabled'
        with pytest.raises(ValueError, match='workspace_forbidden'):
            await refresh(rotated['refresh_token'])
        async with engine.begin() as conn:
            await conn.execute(sa.update(HarnessBinding).where(HarnessBinding.id == binding).values(revoked_at=1))
        assert await oauth.lookup_device(binding, payload['device_kid']) is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_issue_requires_an_enrolled_totp_credential(tmp_path, monkeypatch):
    ap, engine, account, workspace, credential, key, service, devices, kid = await _setup(tmp_path, monkeypatch)
    try:
        handoffs = HarnessHandoffs(ap)
        async with engine.begin() as conn:
            await conn.execute(sa.update(TotpCredential).values(confirmed_at=None))
        with pytest.raises(ValueError) as raised:
            await handoffs.issue(devices[0]['binding_id'], devices[0]['device_id'], account, workspace.uuid)
        assert str(raised.value) == 'invalid_grant'
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_issue_requires_a_workspace_membership(tmp_path, monkeypatch):
    """An account with no membership in the workspace gets no ticket.

    ``issue`` resolves the membership before it touches the credential, and that
    lookup raises ``WorkspaceNotFoundError`` (not ``ValueError``) for an outsider.
    """
    ap, engine, account, workspace, credential, key, service, devices, kid = await _setup(tmp_path, monkeypatch)
    try:
        handoffs = HarnessHandoffs(ap)
        other = type('Account', (), {'uuid': 'someone-else'})()
        with pytest.raises(WorkspaceNotFoundError):
            await handoffs.issue(devices[0]['binding_id'], devices[0]['device_id'], other, workspace.uuid)
        async with engine.connect() as conn:
            assert await conn.scalar(sa.select(sa.func.count()).select_from(HarnessHandoff)) == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_full_approve_then_single_use_redemption(tmp_path, monkeypatch):
    ap, engine, account, workspace, credential, key, service, devices, kid = await _setup(tmp_path, monkeypatch)
    try:
        handoffs = HarnessHandoffs(ap)
        binding, device = devices[0]['binding_id'], devices[0]['device_id']
        details = await handoffs.issue(binding, device, account, workspace.uuid)
        ticket = details['handoff_ticket']

        assert details['expires_in'] == 180
        assert ticket in details['handoff_url']
        assert await handoffs.preview(ticket) is not None

        # Polling before approval reports pending, not a grant.
        with pytest.raises(ValueError) as raised:
            await handoffs.poll(service, ticket, binding, device, kid)
        assert str(raised.value) == 'authorization_pending'

        assert await handoffs.decide(ticket, code=_code(key)) == 'approved'
        result = await handoffs.poll(service, ticket, binding, device, kid)
        assert result['access_token'] and result['workspace_uuid'] == workspace.uuid

        # The ticket is single use: a second redemption cannot mint another grant.
        with pytest.raises(ValueError) as raised:
            await handoffs.poll(service, ticket, binding, device, kid)
        assert str(raised.value) == 'invalid_grant'
        async with engine.connect() as conn:
            assert await conn.scalar(sa.select(sa.func.count()).select_from(HarnessOAuthGrant)) == 1
            assert await conn.scalar(sa.select(sa.func.count()).select_from(HarnessBinding)) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cancel_creates_no_binding_or_grant(tmp_path, monkeypatch):
    ap, engine, account, workspace, credential, key, service, devices, kid = await _setup(tmp_path, monkeypatch)
    try:
        handoffs = HarnessHandoffs(ap)
        binding, device = devices[0]['binding_id'], devices[0]['device_id']
        ticket = (await handoffs.issue(binding, device, account, workspace.uuid))['handoff_ticket']

        assert await handoffs.decide(ticket) == 'cancelled'
        with pytest.raises(ValueError):
            await handoffs.poll(service, ticket, binding, device, kid)
        async with engine.connect() as conn:
            assert await conn.scalar(sa.select(sa.func.count()).select_from(HarnessOAuthGrant)) == 0
            assert await conn.scalar(sa.select(sa.func.count()).select_from(HarnessBinding)) == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_expired_ticket_redeems_nothing(tmp_path, monkeypatch):
    ap, engine, account, workspace, credential, key, service, devices, kid = await _setup(tmp_path, monkeypatch)
    try:
        handoffs = HarnessHandoffs(ap)
        binding, device = devices[0]['binding_id'], devices[0]['device_id']
        ticket = (await handoffs.issue(binding, device, account, workspace.uuid))['handoff_ticket']
        assert await handoffs.decide(ticket, code=_code(key)) == 'approved'
        async with engine.begin() as conn:
            await conn.execute(sa.update(HarnessHandoff).values(expires_at=int(time.time()) - 1))

        assert await handoffs.preview(ticket) is None
        with pytest.raises(ValueError):
            await handoffs.poll(service, ticket, binding, device, kid)
        async with engine.connect() as conn:
            assert await conn.scalar(sa.select(sa.func.count()).select_from(HarnessOAuthGrant)) == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_another_registered_device_cannot_redeem(tmp_path, monkeypatch):
    ap, engine, account, workspace, credential, key, service, devices, kid = await _setup(tmp_path, monkeypatch)
    try:
        handoffs = HarnessHandoffs(ap)
        binding = devices[0]['binding_id']
        ticket = (await handoffs.issue(binding, devices[0]['device_id'], account, workspace.uuid))['handoff_ticket']
        assert await handoffs.decide(ticket, code=_code(key)) == 'approved'

        # Same ticket, different device on the same binding.
        with pytest.raises(ValueError) as raised:
            await handoffs.poll(service, ticket, binding, devices[1]['device_id'], kid)
        assert str(raised.value) == 'invalid_grant'
        async with engine.connect() as conn:
            assert await conn.scalar(sa.select(sa.func.count()).select_from(HarnessOAuthGrant)) == 0

        # The initiating device can still redeem it afterwards.
        result = await handoffs.poll(service, ticket, binding, devices[0]['device_id'], kid)
        assert result['access_token']
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_wrong_code_is_rejected_and_counted_against_the_attempt_cap(tmp_path, monkeypatch):
    ap, engine, account, workspace, credential, key, service, devices, kid = await _setup(tmp_path, monkeypatch)
    try:
        handoffs = HarnessHandoffs(ap)
        binding, device = devices[0]['binding_id'], devices[0]['device_id']
        ticket = (await handoffs.issue(binding, device, account, workspace.uuid))['handoff_ticket']

        assert await handoffs.decide(ticket, code='000000') == 'invalid'
        assert await handoffs.decide(ticket, code=_code(key)) == 'approved'
        async with engine.connect() as conn:
            # Each decide() consumes one guess, so a wrong then a right code is two.
            assert (await conn.execute(sa.select(HarnessHandoff))).mappings().one()['attempts'] == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_second_ticket_for_the_same_account_is_refused(tmp_path, monkeypatch):
    ap, engine, account, workspace, credential, key, service, devices, kid = await _setup(tmp_path, monkeypatch)
    try:
        handoffs = HarnessHandoffs(ap)
        binding, device = devices[0]['binding_id'], devices[0]['device_id']
        await handoffs.issue(binding, device, account, workspace.uuid)

        with pytest.raises(ValueError) as raised:
            await handoffs.issue(binding, device, account, workspace.uuid)
        assert str(raised.value) == 'handoff_already_pending'
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_password_grant_raises_handoff_for_a_second_factor_account(tmp_path, monkeypatch):
    """The HTS1 password grant must hand off, not fail, when TOTP is enrolled."""
    ap, engine, account, workspace, credential, key, service, devices, kid = await _setup(tmp_path, monkeypatch)
    try:
        with pytest.raises(HandoffRequired) as raised:
            await service.password_grant(
                devices[0]['binding_id'],
                {
                    'grant_type': 'password',
                    'device_id': devices[0]['device_id'],
                    'username': account.user,
                    'password': ap.test_password,
                    'workspace_uuid': workspace.uuid,
                },
            )
        assert raised.value.details['handoff_ticket']
        async with engine.connect() as conn:
            assert await conn.scalar(sa.select(sa.func.count()).select_from(HarnessOAuthGrant)) == 0
    finally:
        await engine.dispose()


def _link_kid(link):
    """The enrollment link carries the instance key kid it was issued against."""
    return link['kid']


async def _issued_grant(ap, engine, account, device, key, kid):
    """Complete a handoff so a real binding, device claim and grant exist."""
    handoffs = HarnessHandoffs(ap)
    binding, dev = device['binding_id'], device['device_id']
    ticket = (await handoffs.issue(binding, dev, account, (await ap.workspace_service.get_singleton_workspace()).uuid))[
        'handoff_ticket'
    ]
    assert await handoffs.decide(ticket, code=_code(key)) == 'approved'
    return await handoffs.poll(HarnessOAuthService(ap), ticket, binding, dev, kid)


@pytest.mark.asyncio
async def test_refresh_rotates_and_invalidates_the_previous_token(tmp_path, monkeypatch):
    ap, engine, account, workspace, credential, key, service, devices, kid = await _setup(tmp_path, monkeypatch)
    try:
        first = await _issued_grant(ap, engine, account, devices[0], key, kid)
        binding, device = devices[0]['binding_id'], devices[0]['device_id']

        second = await service.refresh_grant(first['refresh_token'], binding_id=binding, device_id=device)
        assert second['refresh_token'] != first['refresh_token']
        assert second['access_token']

        # The superseded token is now the previous hash: replaying it is reuse.
        with pytest.raises(ValueError) as raised:
            await service.refresh_grant(first['refresh_token'], binding_id=binding, device_id=device)
        assert str(raised.value) == 'refresh_token_reuse'

        # Reuse revokes the whole family, so the current token dies too.
        async with engine.connect() as conn:
            row = (await conn.execute(sa.select(HarnessOAuthGrant.__table__))).mappings().one()
        assert row['revoked_at'] is not None
        assert row['refresh_generation'] == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_rejects_an_expired_grant(tmp_path, monkeypatch):
    ap, engine, account, workspace, credential, key, service, devices, kid = await _setup(tmp_path, monkeypatch)
    try:
        issued = await _issued_grant(ap, engine, account, devices[0], key, kid)
        async with engine.begin() as conn:
            await conn.execute(sa.update(HarnessOAuthGrant).values(refresh_expires_at=int(time.time()) - 1))

        with pytest.raises(ValueError) as raised:
            await service.refresh_grant(
                issued['refresh_token'], binding_id=devices[0]['binding_id'], device_id=devices[0]['device_id']
            )
        assert str(raised.value) == 'invalid_grant'
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_is_bound_to_its_own_device(tmp_path, monkeypatch):
    ap, engine, account, workspace, credential, key, service, devices, kid = await _setup(tmp_path, monkeypatch)
    try:
        issued = await _issued_grant(ap, engine, account, devices[0], key, kid)

        with pytest.raises(ValueError) as raised:
            await service.refresh_grant(
                issued['refresh_token'],
                binding_id=devices[1]['binding_id'],
                device_id=devices[1]['device_id'],
            )
        assert str(raised.value) == 'invalid_grant'
    finally:
        await engine.dispose()
