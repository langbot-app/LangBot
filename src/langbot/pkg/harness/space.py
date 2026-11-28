"""Exchange Space's redirect-bound code for a device-bound Core enrollment."""

import re
import secrets
import time
import uuid
from urllib.parse import urlencode, urlsplit

import aiohttp
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from ..cloud.directory import DirectoryProjectionUnavailableError
from ..entity.persistence.harness_space import HarnessSpaceAttempt
from ..entity.persistence.user import AccountSource
from ..utils import httpclient
from ..workspace.errors import WorkspaceError
from .oauth import HarnessOAuthService, _hash, _key_bytes, require_cloud_directory_membership

ISSUER = 'https://space.langbot.app'
STATE_PREFIX = 'harness_'
COOKIE = '__Host-langbot-harness-space'
ATTEMPT_TTL = 600
CODE_TTL = 300
_SECRET = re.compile(r'[A-Za-z0-9_-]{43}')
_CODE = re.compile(r'v4_[A-Za-z0-9_-]{1,253}')
_T = HarnessSpaceAttempt.__table__


def secret(value):
    if not isinstance(value, str) or not _SECRET.fullmatch(value):
        raise ValueError('invalid_space_attempt')
    return _hash(value)


class HarnessSpace:
    def __init__(self, ap, bindings):
        self.ap = ap
        self.bindings = bindings
        self.engine = bindings.engine
        self.redirect_uri = f'{bindings.base_url}/auth/space/callback'
        configured = ap.instance_config.data.get('space', {}).get('url', ISSUER)
        parsed = urlsplit(configured)
        if (
            parsed.scheme != 'https'
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path not in ('', '/')
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError('invalid_space_issuer')
        host = f'[{parsed.hostname}]' if ':' in parsed.hostname else parsed.hostname
        self.issuer = f'https://{host}' + (f':{parsed.port}' if parsed.port not in (None, 443) else '')

    def _active(self):
        return (
            _T.c.instance_uuid == self.bindings.instance_uuid,
            _T.c.origin == self.bindings.base_url,
            _T.c.expires_at > int(time.time()),
        )

    async def start(self, payload):
        if payload['instance_uuid'] != self.bindings.instance_uuid:
            raise ValueError('invalid_instance')
        for key in ('x25519_pub', 'ed25519_pub'):
            _key_bytes(payload[key])
        attempt_id = str(uuid.uuid4())
        launch, poll = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        expires_at = now + ATTEMPT_TTL
        async with self.engine.begin() as conn:
            # Keep consumed code fingerprints through the issuer's code lifetime.
            await conn.execute(_T.delete().where(_T.c.expires_at <= now - CODE_TTL))
            await conn.execute(
                _T.insert().values(
                    id=attempt_id,
                    instance_uuid=self.bindings.instance_uuid,
                    origin=self.bindings.base_url,
                    expires_at=expires_at,
                    launch_hash=secret(launch),
                    poll_hash=secret(poll),
                    phase='created',
                    device={key: payload[key] for key in ('device_kid', 'x25519_pub', 'ed25519_pub')},
                )
            )
        return {
            'attempt_id': attempt_id,
            'poll_token': poll,
            'expires_at': expires_at,
            'browser_url': f'{self.bindings.base_url}/api/v1/harness/space/authorize?launch={launch}',
        }

    async def launch(self, launch):
        state, cookie = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        async with self.engine.begin() as conn:
            result = await conn.execute(
                _T.update()
                .where(
                    *self._active(),
                    _T.c.launch_hash == secret(launch),
                    _T.c.phase == 'created',
                )
                .values(launch_hash=None, state_hash=secret(state), cookie_hash=secret(cookie), phase='browser')
            )
            if result.rowcount != 1:
                raise ValueError('invalid_space_attempt')
        params = urlencode(
            {'redirect_uri': self.redirect_uri, 'state': STATE_PREFIX + state, 'code_contract': 'redirect-v1'}
        )
        return f'{self.issuer}/auth/authorize?{params}', cookie

    async def complete(self, *, state, cookie, code):
        if (
            not isinstance(state, str)
            or not state.startswith(STATE_PREFIX)
            or not isinstance(code, str)
            or not _CODE.fullmatch(code)
        ):
            raise ValueError('invalid_space_attempt')
        try:
            async with self.engine.begin() as conn:
                claimed = (
                    (
                        await conn.execute(
                            _T.update()
                            .where(
                                *self._active(),
                                _T.c.phase == 'browser',
                                _T.c.state_hash == secret(state[len(STATE_PREFIX) :]),
                                _T.c.cookie_hash == secret(cookie),
                            )
                            .values(phase='exchanging', state_hash=_hash(f'code:{code}'), cookie_hash=None)
                            .returning(_T)
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
        except IntegrityError:
            raise ValueError('invalid_space_attempt') from None
        if claimed is None:
            raise ValueError('invalid_space_attempt')
        try:
            subject, workspace_uuid = await self._exchange(code)
            if workspace_uuid:
                await require_cloud_directory_membership(self.ap, subject, workspace_uuid)
            account = await self.ap.user_service.get_user_by_space_account_uuid(subject)
            if (
                account is None
                or account.status != 'active'
                or (
                    workspace_uuid
                    and (account.uuid != subject or account.source != AccountSource.CLOUD_PROJECTION.value)
                )
            ):
                raise ValueError('space_account_not_linked')
            if claimed['expires_at'] <= int(time.time()):
                raise ValueError('invalid_space_attempt')
            data = await HarnessOAuthService(self.ap).begin_account_enrollment(
                self.bindings,
                account.uuid,
                claimed['device'],
                space_subject=subject,
                cloud_workspace=workspace_uuid,
            )
        except (
            ValueError,
            aiohttp.ClientError,
            TimeoutError,
            DirectoryProjectionUnavailableError,
            WorkspaceError,
        ) as exc:
            error = (
                str(exc) if str(exc) in {'space_account_not_linked', 'workspace_forbidden'} else 'space_exchange_failed'
            )
            await self._finish(claimed['id'], 'failed', {'error': error})
            raise ValueError(error) from None
        await self._finish(claimed['id'], 'approved', data)

    async def _finish(self, attempt_id, phase, result):
        async with self.engine.begin() as conn:
            await conn.execute(
                _T.update()
                .where(
                    *self._active(),
                    _T.c.id == attempt_id,
                    _T.c.phase == 'exchanging',
                )
                .values(phase=phase, result=result)
            )

    async def poll(self, attempt_id, token):
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    sa.select(_T.c.phase, _T.c.result).where(
                        *self._active(),
                        _T.c.id == attempt_id,
                        _T.c.poll_hash == secret(token),
                    )
                )
            ).one_or_none()
        if row is None:
            raise ValueError('invalid_space_attempt')
        if row.phase not in ('approved', 'failed'):
            return {'status': 'pending'}
        return {'status': row.phase, **row.result}

    async def _exchange(self, code):
        # The origin and endpoints are part of this trust contract, not request data.
        session = httpclient.get_session()
        limits = {'allow_redirects': False, 'timeout': aiohttp.ClientTimeout(total=10)}

        async def data(response):
            if response.status != 200:
                raise ValueError('space_exchange_failed')
            result = await httpclient.read_json_limited(response)
            if not isinstance(result, dict) or result.get('code') != 0 or not isinstance(result.get('data'), dict):
                raise ValueError('space_exchange_failed')
            return result['data']

        async with session.post(
            f'{self.issuer}/api/v1/accounts/oauth/token',
            json={
                'code': code,
                'redirect_uri': self.redirect_uri,
                'instance_id': self.bindings.instance_uuid,
                'workspace_uuids': [],
                'workspace_created_ats': {},
            },
            **limits,
        ) as response:
            tokens = await data(response)
        bearer = tokens.get('access_token')
        workspace_uuid = tokens.get('cloud_workspace_uuid')
        if not isinstance(bearer, str) or not bearer:
            raise ValueError('space_exchange_failed')
        if self.bindings.cloud:
            if not isinstance(workspace_uuid, str) or str(uuid.UUID(workspace_uuid)) != workspace_uuid:
                raise ValueError('space_exchange_failed')
        elif workspace_uuid:
            raise ValueError('space_exchange_failed')
        async with session.get(
            f'{self.issuer}/api/v1/accounts/me', headers={'Authorization': f'Bearer {bearer}'}, **limits
        ) as response:
            profile = await data(response)
        account = profile.get('account')
        subject = account.get('uuid') if isinstance(account, dict) else None
        if not isinstance(subject, str) or not 0 < len(subject) <= 36:
            raise ValueError('space_exchange_failed')
        return subject, workspace_uuid or None
