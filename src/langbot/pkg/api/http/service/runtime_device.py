"""Short-lived CLI-initiated authorization on the Runtime gateway's Core process."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import time
from dataclasses import dataclass

from ....agent.runner.runtime_access import account
from ....entity.runtime_harness import builtin_harnesses
from ..authz import Permission, PermissionDeniedError, require_permission
from .runtime_pairing import PAIR_TTL, RuntimePairing, _name, _shared

_PROGRAMS = frozenset(builtin_harnesses())
_ADAPTERS = {'codex', 'claude-code'}
_MAX_ACTIVE = 1024
_MAX_PER_ADDRESS = 32


def _key(value, size):
    if not isinstance(value, str) or len(value) != size or not re.fullmatch('[a-zA-Z0-9_-]+', value):
        raise ValueError('Invalid authorization link')
    return hashlib.sha256(value.encode('ascii')).digest()


def _programs(values, allowed):
    if (
        not isinstance(values, list)
        or len(values) > len(allowed)
        or any(not isinstance(item, str) or item not in allowed for item in values)
        or len(values) != len(set(values))
    ):
        raise ValueError('Invalid program selection')
    return values


@dataclass
class _Request:
    source: str
    device: bytes
    browser: bytes
    display_code: str
    expires: float
    name: str
    programs: list[str]
    installable: list[str]
    status: str = 'pending'
    invitation: str = ''


class RuntimeDevices:
    """One browser decision and one CLI redemption. Neither party gets the other's secret."""

    def __init__(self, pairing: RuntimePairing):
        self.pairing = pairing
        self.pending: dict[bytes, _Request] = {}
        self.links: dict[bytes, _Request] = {}

    def _discard(self, entry):
        self.pending.pop(entry.device, None)
        self.links.pop(entry.browser, None)
        entry.invitation = ''

    def start(self, source, body):
        if set(body) - {'name', 'programs', 'installable'}:
            raise ValueError('Unexpected field')
        name = _name(body.get('name'))
        programs = _programs(body.get('programs'), _PROGRAMS)
        installable = _programs(body.get('installable', []), _ADAPTERS.difference(programs))
        if (
            len(self.pending) >= _MAX_ACTIVE
            or sum(r.source == source for r in self.pending.values()) >= _MAX_PER_ADDRESS
        ):
            raise BlockingIOError
        device, browser = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        display = secrets.token_hex(4).upper()
        entry = _Request(
            source,
            _key(device, 43),
            _key(browser, 32),
            display[:4] + '-' + display[4:],
            time.monotonic() + PAIR_TTL,
            name,
            programs,
            installable,
        )
        self.pending[entry.device] = self.links[entry.browser] = entry
        asyncio.get_running_loop().call_later(PAIR_TTL, self._discard, entry)
        return {
            'device_code': device,
            'user_code': browser,
            'display_code': entry.display_code,
            'verification_uri': '/home/runtimes/activate',
            'interval': 2,
            'expires_in': PAIR_TTL,
        }

    def _lookup(self, context, body):
        require_permission(context, Permission.RUNTIME_OPERATE)
        if not account(context):
            raise PermissionDeniedError(Permission.RUNTIME_OPERATE.value)
        entry = self.links.get(_key(body.get('user_code'), 32))
        if not entry or entry.expires <= time.monotonic():
            raise ValueError('Unknown or expired authorization link')
        return entry

    def inspect(self, context, body):
        entry = self._lookup(context, body)
        return {
            'name': entry.name,
            'display_code': entry.display_code,
            'programs': entry.programs,
            'installable': entry.installable,
            'expires_in': max(1, int(entry.expires - time.monotonic())),
        }

    async def confirm(self, context, body):
        entry = self._lookup(context, body)
        if set(body) - {'user_code', 'approve', 'programs', 'shared'} or type(body.get('approve')) is not bool:
            raise ValueError('Invalid decision')
        selected = _programs(body.get('programs', []), entry.programs + entry.installable)
        shared = _shared(body.get('shared', False))
        # Claim the link before the first await, including across different Workspaces.
        del self.links[entry.browser]
        if not body['approve']:
            entry.status = 'denied'
            return {'status': entry.status}
        try:
            invite = await self.pairing.issue(context, {'name': entry.name, 'shared': shared})
        except BaseException:
            self._discard(entry)
            raise
        entry.status, entry.invitation, entry.programs = 'approved', invite['code'], selected
        return {'status': entry.status, 'runtime_id': invite['runtime_id']}

    async def poll(self, body):
        entry = self.pending.get(_key(body.get('device_code'), 43))
        if not entry or entry.expires <= time.monotonic():
            return {'status': 'expired'}
        if entry.status == 'pending':
            return {'status': 'pending'}
        code = entry.invitation
        self._discard(entry)
        if entry.status == 'denied':
            return {'status': 'denied'}
        # Exchange still enforces revocation, expiry and active membership.
        connection = await self.pairing.exchange(code)
        if not connection:
            return {'status': 'expired'}
        return {'status': 'approved', 'programs': entry.programs, **connection}
