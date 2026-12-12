from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from ....utils import paths


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def launcher_key() -> bytes:
    try:
        value = Path(paths.get_data_path('desktop-launcher.key')).read_bytes().strip()
    except OSError:
        return b''
    return value if len(value) >= 32 else b''


@dataclass
class Handoff:
    mode: str
    secret_hash: str
    expires_at: float
    outcome: dict = field(default_factory=lambda: {'status': 'pending'})
    polls: list[float] = field(default_factory=list)


class DesktopSessions:
    def __init__(self) -> None:
        self.handoffs: dict[str, Handoff] = {}
        self.codes: dict[str, tuple[float, str, str]] = {}

    def issue_handoff(self, state: str, mode: str) -> dict:
        identifier, secret = _digest(state), secrets.token_urlsafe(32)
        self.handoffs[identifier] = Handoff(mode, _digest(secret), time.monotonic() + 600)
        asyncio.get_running_loop().call_later(600, self.handoffs.pop, identifier, None)
        return {'id': identifier, 'secret': secret, 'expires_in': 600}

    def for_callback(self, state: object) -> Handoff | None:
        return self.handoffs.get(_digest(state)) if isinstance(state, str) else None

    def poll(self, identifier: object, secret: object) -> dict | None:
        record = self.handoffs.get(identifier) if isinstance(identifier, str) else None
        expected = record.secret_hash if record else '0' * 64
        matches = hmac.compare_digest(expected, _digest(secret if isinstance(secret, str) else ''))
        now = time.monotonic()
        if not matches or record is None or record.expires_at <= now:
            return None
        record.polls[:] = [stamp for stamp in record.polls if stamp > now - 1]
        if len(record.polls) >= 2:
            raise BlockingIOError('Polling too frequently')
        record.polls.append(now)
        if record.outcome['status'] != 'pending':
            del self.handoffs[identifier]
        return record.outcome

    def issue_code(self, token: str, user: str) -> str:
        code = secrets.token_urlsafe(32)
        digest = _digest(code)
        self.codes[digest] = (time.monotonic() + 60, token, user)
        asyncio.get_running_loop().call_later(60, self.codes.pop, digest, None)
        return code

    def redeem(self, code: object) -> dict | None:
        entry = self.codes.pop(_digest(code), None) if isinstance(code, str) else None
        if entry and entry[0] > time.monotonic():
            return {'token': entry[1], 'user': entry[2]}
        return None
