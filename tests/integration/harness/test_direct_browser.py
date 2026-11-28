"""Serve the built Harness UI with real Core authentication, HTS1, and SQLite."""

import asyncio
import json
import os
import secrets
import subprocess
from pathlib import Path

import pytest
import sqlalchemy as sa
from hypercorn.asyncio.run import worker_serve
from hypercorn.utils import wrap_app
from quart import request, send_from_directory
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.controller.groups.harness import HarnessRouterGroup
from langbot.pkg.api.http.controller.main import HTTPController
from langbot.pkg.entity.persistence.harness_instance_key import HarnessInstanceKey, HarnessKeyAck
from langbot.pkg.entity.persistence.harness_oauth import HarnessDevice, HarnessOAuthGrant
from langbot.pkg.entity.persistence.harness_registration import HarnessBinding, HarnessRegistrationLink
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState, WorkspaceMembership
from langbot.pkg.harness import wiring
from langbot.pkg.utils import constants

from test_http_rpc import application, https_config


@pytest.mark.integration
@pytest.mark.parametrize('scenario', ['bind', 'revoked'])
async def test_direct_browser(tmp_path, monkeypatch, scenario):
    required = ['HARNESS_WEB_DIST', 'HARNESS_BROWSER_NSSDB', 'HARNESS_CERTUTIL']
    if not all(os.getenv(name) for name in required):
        pytest.skip('Set ' + ', '.join(required) + ' to run trusted Chromium acceptance')
    dist = Path(os.environ['HARNESS_WEB_DIST']).resolve()
    assert (dist / 'index.html').is_file()
    monkeypatch.setattr(constants, 'instance_id', 'password-test-instance')
    config = https_config(tmp_path / 'cert.pem', tmp_path / 'key.pem')

    def openssl(*args):
        subprocess.run(['openssl', *args], cwd=tmp_path, check=True, capture_output=True)

    openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=Harness Browser Test CA',
            '-keyout', 'ca.key', '-out', 'ca.pem', '-addext', 'basicConstraints=critical,CA:TRUE')
    openssl('req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=127.0.0.1', '-keyout', 'key.pem', '-out', 'req.pem')
    (tmp_path / 'leaf.ext').write_text('subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n')
    openssl('x509', '-req', '-in', 'req.pem', '-CA', 'ca.pem', '-CAkey', 'ca.key', '-CAcreateserial',
            '-days', '1', '-extfile', 'leaf.ext', '-out', 'cert.pem')
    nickname = f'Harness test {secrets.token_hex(8)}'

    def certutil(*args):
        subprocess.run([os.environ['HARNESS_CERTUTIL'], '-d', 'sql:' + os.environ['HARNESS_BROWSER_NSSDB'],
                        *args, '-n', nickname], check=True, capture_output=True)

    sockets = config.create_sockets()
    origin = f'https://127.0.0.1:{sockets.secure_sockets[0].getsockname()[1]}'
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "direct.db"}')
    ap = application(engine, origin, secrets.token_hex(32))
    ap.instance_config.data['harness']['client_origin'] = origin
    async with engine.begin() as conn:
        for model in (User, Workspace, WorkspaceExecutionState, WorkspaceMembership, HarnessRegistrationLink,
                      HarnessBinding, HarnessInstanceKey, HarnessKeyAck, HarnessDevice, HarnessOAuthGrant):
            await conn.run_sync(model.__table__.create)
    email, password = 'direct@example.test', secrets.token_urlsafe(32)
    account = await ap.user_service.create_initial_account(email, password)
    workspace = await ap.workspace_service.get_singleton_workspace()
    await wiring.install(ap)
    controller = HTTPController(ap)
    await HarnessRouterGroup(ap, controller.quart_app).initialize()
    app = controller.quart_app
    probe = secrets.token_urlsafe(32)

    @app.post('/_test/revoke')
    async def revoke():
        assert request.headers.get('Authorization') == f'Bearer {probe}'
        async with engine.begin() as conn:
            await conn.execute(sa.delete(WorkspaceMembership).where(WorkspaceMembership.account_uuid == account.uuid))
        return {'ok': True}

    @app.get('/')
    async def index():
        return await send_from_directory(dist, 'index.html')

    @app.get('/assets/<path:filename>')
    async def asset(filename):
        return await send_from_directory(dist / 'assets', filename)

    certutil('-A', '-i', str(tmp_path / 'ca.pem'), '-t', 'C,,')
    stop = asyncio.Event()
    server = asyncio.create_task(worker_serve(wrap_app(app, config.wsgi_max_body_size, None), config,
                                            sockets=sockets, shutdown_trigger=stop.wait))
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            'node', str(Path(__file__).with_name('direct-browser.mjs')),
            env={**os.environ, 'HARNESS_DIRECT_TEST': json.dumps(dict(origin=origin, email=email, password=password,
                 workspace=workspace.uuid, scenario=scenario, probe=probe))},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        async with asyncio.timeout(42):
            stdout, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode()
        print(stdout.decode(), end='')
        async with engine.connect() as conn:
            for model in [HarnessBinding, HarnessOAuthGrant]:
                assert await conn.scalar(sa.select(sa.func.count()).select_from(model)) == int(scenario == 'bind')
    finally:
        if process and process.returncode is None:
            process.kill()
            await process.wait()
        stop.set()
        await server
        await engine.dispose()
        certutil('-D')
