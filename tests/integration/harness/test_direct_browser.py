"""Serve the built Harness UI with real Core authentication, HTS1, and SQLite."""

import asyncio
import json
import os
import secrets
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from hypercorn.asyncio.run import worker_serve
from hypercorn.utils import wrap_app
from quart import request, send_from_directory
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.controller.groups.harness import HarnessRouterGroup
from langbot.pkg.api.http.controller.main import HTTPController
from langbot.pkg.api.http.service import totp
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.entity.persistence.harness_instance_key import HarnessInstanceKey, HarnessKeyAck
from langbot.pkg.entity.persistence.harness_oauth import HarnessDevice, HarnessOAuthGrant
from langbot.pkg.entity.persistence.harness_registration import HarnessBinding, HarnessRegistrationLink
from langbot.pkg.entity.persistence.harness_space import HarnessSpaceAttempt
from langbot.pkg.entity.persistence.totp import TotpCredential, TotpRecoveryCode
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState, WorkspaceMembership
from langbot.pkg.harness import wiring
from langbot.pkg.harness.binding import HarnessBindings
from langbot.pkg.harness.space import HarnessSpace
from langbot.pkg.platform.adapters.harness.adapter import HarnessAdapter
from langbot.pkg.utils import constants
from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

from test_http_rpc import application, https_config


@pytest.mark.integration
@pytest.mark.parametrize('scenario', ['bind', 'first-chat', 'revoked', 'totp-retry', 'password-with-space', 'space-fixture', 'no-auth'])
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
    ap.instance_config.data['harness']['space_authorization'] = scenario in {'password-with-space', 'space-fixture'}
    if scenario == 'no-auth':
        original_metadata = HarnessBindings.instance_metadata

        def metadata(self):
            result = original_metadata(self)
            result['capabilities']['direct_password_enrollment'] = False
            return result

        monkeypatch.setattr(HarnessBindings, 'instance_metadata', metadata)
    async with engine.begin() as conn:
        for model in (User, Workspace, WorkspaceExecutionState, WorkspaceMembership, HarnessRegistrationLink,
                      HarnessBinding, HarnessInstanceKey, HarnessKeyAck, HarnessDevice, HarnessOAuthGrant, HarnessSpaceAttempt):
            await conn.run_sync(model.__table__.create)
    email, password = 'direct@example.test', secrets.token_urlsafe(32)
    account = await ap.user_service.create_initial_account(email, password)
    codes = {}
    if scenario == 'totp-retry':
        async with engine.begin() as conn:
            for model in (TotpCredential, TotpRecoveryCode):
                await conn.run_sync(model.__table__.create)
        counter = totp._totp_counter(30)
        monkeypatch.setattr(totp, '_totp_counter', lambda period: counter)
        ap.totp_service = totp.TotpService(ap)
        await ap.totp_service.begin_enrollment(account.uuid, email)
        credential = await ap.totp_service.get_credential(account.uuid)
        secret = ap.totp_service._decrypt_secret(credential.secret_ciphertext, credential.key_version).decode()
        key = totp._decode_secret(secret)
        previous, current, following = (totp._hotp(key, counter + offset, 6) for offset in (-1, 0, 1))
        await ap.totp_service.confirm_enrollment(account.uuid, previous)
        wrong = next(code for code in ('000000', '000001', '000002', '000003')
                     if code not in {previous, current, following})
        codes = {'valid': current, 'invalid': wrong}
    if scenario == 'space-fixture':
        async with engine.begin() as conn:
            await conn.execute(sa.update(User).where(User.uuid == account.uuid).values(space_account_uuid='browser-test-subject'))

        async def exchange(self, code):
            assert code == 'v4_' + 'a' * 64
            return 'browser-test-subject', None

        monkeypatch.setattr(HarnessSpace, '_exchange', exchange)
    workspace = await ap.workspace_service.get_singleton_workspace()
    dispatches = []
    if scenario == 'first-chat':
        async with engine.begin() as conn:
            await conn.run_sync(Agent.__table__.create)
            await conn.execute(
                sa.insert(Agent).values(uuid='first-chat-agent', name='Fixture Agent', workspace_uuid=workspace.uuid)
            )
        adapter = HarnessAdapter.model_construct(config={}, logger=ap.logger, listeners={})

        async def dispatch(event, processor):
            dispatches.append((processor, str(event.message_chain)))
            await adapter.reply_message(event, MessageChain([Plain(text='pong from the Harness chat fixture')]))

        async def ensure_bot(ctx, processor):
            assert (ctx.workspace_uuid, ctx.account_uuid, processor) == (workspace.uuid, account.uuid, 'first-chat-agent')
            return SimpleNamespace(enable=True, adapter=adapter, dispatch_harness_message=dispatch)

        ap.bot_service = SimpleNamespace(ensure_harness_processor_bot=ensure_bot)
    await wiring.install(ap)
    controller = HTTPController(ap)
    if scenario == 'first-chat':
        controller.register_harness_route()
    await HarnessRouterGroup(ap, controller.quart_app).initialize()
    app = controller.quart_app
    probe = secrets.token_urlsafe(32)

    @app.get('/auth/space/callback')
    async def fixture_callback_page():
        assert scenario == 'space-fixture'
        return '<!doctype html><title>Space exchange test callback fixture</title>'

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

    certdb = 'sql:' + os.environ['HARNESS_BROWSER_NSSDB']
    subprocess.run([os.environ['HARNESS_CERTUTIL'], '-d', certdb, '-A', '-i', str(tmp_path / 'ca.pem'),
                    '-t', 'C,,', '-n', nickname], check=True, capture_output=True)
    subprocess.run([os.environ['HARNESS_CERTUTIL'], '-d', 'sql:' + str(Path.home() / '.pki/nssdb'),
                    '-A', '-i', str(tmp_path / 'ca.pem'), '-t', 'C,,', '-n', nickname], check=True, capture_output=True)
    stop = asyncio.Event()
    server = asyncio.create_task(worker_serve(wrap_app(app, config.wsgi_max_body_size, None), config,
                                            sockets=sockets, shutdown_trigger=stop.wait))
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            'node', str(Path(__file__).with_name('direct-browser.mjs')),
            env={**os.environ, 'HARNESS_DIRECT_TEST': json.dumps(dict(origin=origin, email=email, password=password,
                 workspace=workspace.uuid, scenario=scenario, probe=probe, codes=codes))},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        async with asyncio.timeout(42):
            stdout, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode()
        print(stdout.decode(), end='')
        if scenario == 'first-chat':
            assert dispatches == [('first-chat-agent', 'ping from Harness Web')]
        async with engine.connect() as conn:
            for model in [HarnessBinding, HarnessOAuthGrant]:
                assert await conn.scalar(sa.select(sa.func.count()).select_from(model)) == int(
                    scenario not in {'revoked', 'totp-retry', 'no-auth'}
                )
    finally:
        if process and process.returncode is None:
            process.kill()
            await process.wait()
        stop.set()
        await server
        await engine.dispose()
        certutil('-D')
        subprocess.run([os.environ['HARNESS_CERTUTIL'], '-d', 'sql:' + str(Path.home() / '.pki/nssdb'),
                        '-D', '-n', nickname], check=False, capture_output=True)
