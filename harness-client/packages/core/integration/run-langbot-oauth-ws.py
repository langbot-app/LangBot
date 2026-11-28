"""Run OAuth-over-HTS1 checks against an isolated checkout of LangBot."""

import asyncio
import base64
import json
import logging
import os
import secrets
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from hypercorn.asyncio.run import worker_serve
from hypercorn.config import Config
from hypercorn.utils import wrap_app
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.controller.main import HTTPController
from langbot.pkg.api.http.service.totp import _derive_wrapping_key
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.entity.persistence.harness_instance_key import HarnessInstanceKey
from langbot.pkg.entity.persistence.harness_oauth import HarnessDevice, HarnessOAuthGrant
from langbot.pkg.entity.persistence.harness_registration import HarnessBinding
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceMembership
from langbot.pkg.harness.crypto.transport import HarnessTransportFactory
from langbot.pkg.utils import constants


def b64(raw):
    return base64.b64encode(raw).decode()


async def main():
    instance_id, account_id, workspace_id, other_workspace_id = (str(uuid.uuid4()) for _ in range(4))
    binding_id, device_id, grant_id = (str(uuid.uuid4()) for _ in range(3))
    device_kid = f'test-{uuid.uuid4()}'
    kid = f'test-server-{uuid.uuid4()}'
    secret = secrets.token_urlsafe(40)
    now = int(time.time())
    server_x, client_x = x25519.X25519PrivateKey.generate(), x25519.X25519PrivateKey.generate()
    server_ed, client_ed = ed25519.Ed25519PrivateKey.generate(), ed25519.Ed25519PrivateKey.generate()
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    secret_bundle = json.dumps({'x25519': b64(server_x.private_bytes_raw()), 'ed25519': b64(server_ed.private_bytes_raw())})
    models = (User, Workspace, WorkspaceMembership, Agent, HarnessInstanceKey, HarnessBinding, HarnessDevice, HarnessOAuthGrant)
    async with engine.begin() as db:
        for model in models:
            await db.run_sync(model.__table__.create)
        await db.execute(User.__table__.insert().values(uuid=account_id, user='oauth-test', normalized_email='oauth@example.test',
                                                        status='active', password=''))
        await db.execute(Workspace.__table__.insert().values(uuid=workspace_id, instance_uuid=instance_id,
            name='oauth-ws', slug='oauth-ws'))
        await db.execute(WorkspaceMembership.__table__.insert().values(uuid=str(uuid.uuid4()), workspace_uuid=workspace_id,
            account_uuid=account_id, status='active', role='owner'))
        await db.execute(Agent.__table__.insert().values(uuid=str(uuid.uuid4()), workspace_uuid=workspace_id, name='Test agent'))
        await db.execute(HarnessInstanceKey.__table__.insert().values(kid=kid,
            x25519_pub=b64(server_x.public_key().public_bytes_raw()), ed25519_pub=b64(server_ed.public_key().public_bytes_raw()),
            priv_ciphertext=Fernet(_derive_wrapping_key(secret, 1)).encrypt(secret_bundle.encode()).decode()))
        await db.execute(HarnessBinding.__table__.insert().values(id=binding_id, instance_uuid=instance_id,
            issuer_workspace_uuid=workspace_id, created_at=now))
        await db.execute(HarnessDevice.__table__.insert().values(id=device_id, binding_id=binding_id, device_kid=device_kid,
            x25519_pub=b64(client_x.public_key().public_bytes_raw()), ed25519_pub=b64(client_ed.public_key().public_bytes_raw()),
            platform='integration', account_uuid=account_id, created_at=now))
        await db.execute(HarnessOAuthGrant.__table__.insert().values(id=grant_id, binding_id=binding_id, device_id=device_id,
            account_uuid=account_id, workspace_uuid=workspace_id, scope='workspace.view resource.view agent.run',
            refresh_token_hash=secrets.token_hex(32), refresh_generation=0, refresh_expires_at=now + 86400,
            created_at=now))

    constants.instance_id = instance_id
    membership_access = SimpleNamespace(
        workspace=SimpleNamespace(uuid=workspace_id),
        execution=SimpleNamespace(instance_uuid=instance_id, placement_generation=1),
        membership=SimpleNamespace(uuid='membership', role='owner', projection_revision=0),
    )

    async def execute(statement):
        async with engine.connect() as db:
            return await db.execute(statement)

    ap = SimpleNamespace(
        instance_config=SimpleNamespace(data={'system': {'jwt': {'secret': secret, 'expire': 60}}}),
        workspace_service=SimpleNamespace(instance_uuid=instance_id),
        workspace_collaboration_service=SimpleNamespace(resolve_account_workspace=AsyncMock(return_value=membership_access)),
        user_service=SimpleNamespace(get_user_by_uuid=AsyncMock(return_value=SimpleNamespace(uuid=account_id))),
        persistence_mgr=SimpleNamespace(get_db_engine=lambda: engine, execute_async=execute),
        platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=None)),
        logger=logging.getLogger('harness-oauth-integration'),
    )

    async def lookup(_harness_id, selector):
        if selector != device_kid:
            return None
        return {'x25519_pub': b64(client_x.public_key().public_bytes_raw()),
                'ed25519_pub': b64(client_ed.public_key().public_bytes_raw())}

    ap.harness_transport_factory = HarnessTransportFactory(ap, lookup)
    access_token = jwt.encode({'typ': 'langbot_harness_at', 'gid': grant_id, 'sub': account_id, 'ws': workspace_id,
        'bid': binding_id, 'dev': device_id, 'scp': ['workspace.view', 'resource.view', 'agent.run'],
        'iss': instance_id, 'exp': now + 3600, 'iat': now}, secret, algorithm='HS256')
    controller = HTTPController(ap)
    controller.register_harness_route()
    from langbot.pkg.api.http.controller.groups.harness import HarnessRouterGroup

    await HarnessRouterGroup(ap, controller.quart_app).initialize()
    config = Config()
    config.bind = ['127.0.0.1:0']
    sockets = config.create_sockets()
    port = sockets.insecure_sockets[0].getsockname()[1]
    stop = asyncio.Event()
    server = asyncio.create_task(worker_serve(wrap_app(controller.quart_app, config.wsgi_max_body_size, None), config,
        sockets=sockets, shutdown_trigger=stop.wait))
    fixture = {
        'url': f'ws://127.0.0.1:{port}/api/v1/harness/ws?harness_id={binding_id}&device_kid={device_kid}',
        'revokeUrl': f'http://127.0.0.1:{port}/api/v1/harness/devices/{device_id}/revoke',
        'accessToken': access_token, 'kid': kid, 'workspaceId': workspace_id,
        'otherWorkspaceId': other_workspace_id, 'processorId': str(uuid.uuid4()),
        'serverX': b64(server_x.public_key().public_bytes_raw()), 'serverEd': b64(server_ed.public_key().public_bytes_raw()),
        'clientX': b64(client_x.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())),
        'clientEd': b64(client_ed.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())),
    }
    env = {**os.environ, 'HARNESS_OAUTH_WS_FIXTURE': json.dumps(fixture)}
    client = Path(__file__).with_name('oauth-ws.mjs')
    try:
        process = await asyncio.create_subprocess_exec('node', str(client), env=env, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        async with asyncio.timeout(15):
            stdout, stderr = await process.communicate()
        if process.returncode:
            raise RuntimeError(stderr.decode() or stdout.decode())
        print(stdout.decode().strip())
    finally:
        stop.set()
        await server
        await engine.dispose()


asyncio.run(main())
