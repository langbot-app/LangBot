import asyncio
import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from quart import Quart
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.controller.groups.harness import HarnessRouterGroup
from langbot.pkg.entity.persistence.harness_instance_key import HarnessInstanceKey
from langbot.pkg.entity.persistence.harness_oauth import HarnessDevice, HarnessOAuthGrant
from langbot.pkg.entity.persistence.harness_registration import HarnessBinding, HarnessRegistrationLink
from langbot.pkg.harness import wiring
from langbot.pkg.harness.binding import HarnessBindings
from langbot.pkg.harness.oauth import HarnessOAuthService
from langbot.pkg.utils import constants


def _payload(link):
    fragment = link['url'].split('#')[1]
    return json.loads(base64.urlsafe_b64decode(fragment + '=' * (-len(fragment) % 4)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'payload',
    [
        {'grant_type': 'password', 'username': 'account@example.test', 'password': 'not-a-real-password'},
        {'grant_type': 'refresh_token', 'refresh_token': 'not-a-real-token'},
    ],
)
async def test_legacy_oauth_token_requires_encrypted_transport(payload, monkeypatch):
    password_grant = AsyncMock()
    refresh_grant = AsyncMock()
    monkeypatch.setattr(HarnessOAuthService, 'password_grant', password_grant)
    monkeypatch.setattr(HarnessOAuthService, 'refresh_grant', refresh_grant)
    app = Quart(__name__)
    await HarnessRouterGroup(SimpleNamespace(), app).initialize()

    response = await app.test_client().post('/api/v1/harness/oauth/token', json=payload, scheme='https')

    assert response.status_code == 415
    assert await response.get_json() == {'error': 'encrypted_transport_required'}
    assert response.headers['Cache-Control'] == 'no-store'
    password_grant.assert_not_called()
    refresh_grant.assert_not_called()


async def test_cloud_mode_does_not_expose_partial_harness_enrollment(monkeypatch):
    monkeypatch.setattr(constants, 'instance_id', 'isolated-cloud-instance')
    ap = SimpleNamespace(
        deployment=SimpleNamespace(mode='cloud'),
        instance_config=SimpleNamespace(
            data={
                'harness': {
                    'enabled': True,
                    'instance_origin': 'https://cloud.example',
                    'client_origin': 'https://harness.example',
                }
            }
        ),
    )
    await wiring.install(ap)
    assert not hasattr(ap, 'harness_transport_factory')
    app = Quart(__name__)
    await HarnessRouterGroup(ap, app).initialize()
    client = app.test_client()
    response = await client.post('/api/v1/harness/register', scheme='https', json={'token': 'x' * 43})
    assert response.status_code == 404
    response = await client.post('/api/v1/harness/rpc/handshake', scheme='https', json={})
    assert response.status_code == 404
    assert await response.get_json() == {'code': 'rpc_unavailable'}


@pytest.mark.asyncio
async def test_instance_metadata_requires_secure_enabled_oss_instance(monkeypatch):
    monkeypatch.setattr(constants, 'instance_id', 'metadata-instance')
    ap = SimpleNamespace(
        deployment=SimpleNamespace(mode='oss'),
        instance_config=SimpleNamespace(
            data={
                'harness': {
                    'enabled': True,
                    'instance_origin': 'https://instance.example',
                    'client_origin': 'https://harness.example',
                },
                'system': {'jwt': {'secret': 'metadata-test-secret'}},
            }
        ),
        persistence_mgr=SimpleNamespace(get_db_engine=lambda: object()),
    )
    app = Quart(__name__)
    await HarnessRouterGroup(ap, app).initialize()
    client = app.test_client()

    assert (await client.get('/api/v1/harness/instance')).status_code == 404
    response = await client.get('/api/v1/harness/instance', scheme='https')
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'no-store'
    assert (await response.get_json())['data'] == {
        'instance_uuid': 'metadata-instance',
        'base_url': 'https://instance.example',
        'kind': 'self',
        'protocol': 'HTS1',
        'enrollment_grant_ttl_seconds': 1800,
        'capabilities': {
            'password_authorization': True,
            'direct_password_enrollment': True,
            'space_authorization': False,
            'authorized_resource_listing': True,
        },
    }


@pytest.mark.asyncio
async def test_instance_binding_is_atomic_and_a_link_cannot_be_redeemed_twice(tmp_path, monkeypatch):
    monkeypatch.setattr(constants, 'instance_id', 'instance-identifier')
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "harness.db"}')
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'harness': {
                    'enabled': True,
                    'instance_origin': 'https://instance.example:5300',
                    'client_origin': 'https://harness.example',
                },
                'system': {'jwt': {'secret': 'test-instance-secret'}},
            }
        ),
        deployment=SimpleNamespace(mode='oss'),
        persistence_mgr=SimpleNamespace(get_db_engine=lambda: engine),
    )
    try:
        async with engine.begin() as conn:
            for model in (
                HarnessRegistrationLink,
                HarnessBinding,
                HarnessInstanceKey,
                HarnessDevice,
                HarnessOAuthGrant,
            ):
                await conn.run_sync(model.__table__.create)
        service = HarnessBindings(ap)
        issuer = SimpleNamespace(workspace_uuid='issuer', account_uuid='admin')
        outsider = SimpleNamespace(workspace_uuid='other', account_uuid='another-admin')
        first, second = await asyncio.gather(
            service.issue(issuer, label='Company', preferred_auth='local'),
            service.issue(issuer, label='Company', preferred_auth=None),
        )
        payload = _payload(first)
        assert payload['base_url'] == 'https://instance.example:5300'
        assert payload['pub_ed25519'] == _payload(second)['pub_ed25519']
        async with engine.connect() as conn:
            stored = (await conn.execute(sa.select(HarnessRegistrationLink.token_hash))).scalars().all()
            assert len(stored) == 2 and all(payload['token'] not in digest for digest in stored)

        assert not await service.revoke(outsider, second['id'], links=True)
        assert await service.revoke(issuer, second['id'], links=True)
        assert await service.redeem(_payload(second)['token']) is None
        third = await service.issue(issuer, label='Company', preferred_auth=None)
        async with engine.begin() as conn:
            await conn.execute(
                sa.update(HarnessRegistrationLink)
                .where(HarnessRegistrationLink.id == third['id'])
                .values(expires_at=int(time.time()) - 1)
            )
        assert await service.redeem(_payload(third)['token']) is None

        # Reconstruct the service to verify that the data survives its lifetime.
        service = HarnessBindings(ap)
        results = await asyncio.gather(*(service.redeem(payload['token']) for _ in range(8)))
        (binding,) = [result for result in results if result is not None]
        assert binding['instance_uuid'] == constants.instance_id
        device = await HarnessOAuthService(ap).register_device(
            binding['harness_id'],
            next(result for result in results if result is not None)['enrollment_token'],
            {
                'device_kid': 'device-1',
                'x25519_pub': base64.b64encode(b'x' * 32).decode(),
                'ed25519_pub': base64.b64encode(b'e' * 32).decode(),
                'platform': 'test',
            },
        )
        assert device['device_kid'] == 'device-1'
        assert (await HarnessOAuthService(ap).lookup_device(binding['harness_id'], 'device-1'))['id'] == device[
            'device_id'
        ]
        ap.user_service = SimpleNamespace(authenticate=AsyncMock(side_effect=ValueError('bad credentials')))
        with pytest.raises(ValueError, match='invalid_grant'):
            await HarnessOAuthService(ap).password_grant(
                binding['harness_id'],
                {
                    'grant_type': 'password',
                    'username': 'person@example.test',
                    'password': 'wrong-password',
                    'device_id': device['device_id'],
                    'workspace_uuid': 'workspace-1',
                },
            )
        # Merely redeeming the link and enrolling a device creates only a
        # pending credential. The account grant path finalizes the binding.
        assert await service.list_active(issuer, links=False) == []
        assert await service.list_active(outsider, links=False) == []

        quart_app = Quart(__name__)
        await HarnessRouterGroup(ap, quart_app).initialize()
        client = quart_app.test_client()
        link = await service.issue(issuer, label='Direct registration', preferred_auth='local')
        body = {'token': _payload(link)['token']}
        path = '/api/v1/harness/register'
        assert (await client.post(path, json=body)).status_code == 404
        denied = await client.post(path, scheme='https', headers={'Origin': 'https://other.example'}, json=body)
        assert denied.status_code == 404
        accepted = await client.post(path, scheme='https', headers={'Origin': 'https://harness.example'}, json=body)
        assert accepted.status_code == 200
        assert accepted.headers['Cache-Control'] == 'no-store'
        assert (await accepted.get_json())['instance_uuid'] == constants.instance_id
        assert await service.list_active(issuer, links=False) == []
    finally:
        await engine.dispose()
