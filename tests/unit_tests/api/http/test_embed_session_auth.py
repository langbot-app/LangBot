"""Embed session authentication must fail closed on partial Turnstile config."""

from __future__ import annotations

import hashlib
import hmac
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from langbot.pkg.api.http.controller.groups.pipelines.embed import EmbedRouterGroup


BOT_UUID = 'a1b2c3d4-5678-90ab-cdef-123456789abc'


def _router(adapter_config: dict) -> tuple[EmbedRouterGroup, SimpleNamespace]:
    runtime_bot = SimpleNamespace(bot_entity=SimpleNamespace(uuid=BOT_UUID, adapter_config=adapter_config))
    return EmbedRouterGroup(SimpleNamespace(), MagicMock()), runtime_bot


def _session_token(secret: str, timestamp: float | None = None) -> str:
    ts = str(timestamp if timestamp is not None else time.time())
    mac = hmac.new(secret.encode(), ts.encode(), hashlib.sha256).hexdigest()
    return f'{ts}.{mac}'


def test_public_embed_mode_accepts_anonymous_session_when_turnstile_is_unconfigured():
    router, bot = _router({'turnstile_site_key': '', 'turnstile_secret_key': ''})

    assert router._verify_session_token_value('', bot) is True


def test_partial_turnstile_config_rejects_session_token_instead_of_bypassing_verification():
    router, bot = _router({'turnstile_site_key': 'site-key', 'turnstile_secret_key': ''})

    assert router._verify_session_token_value('', bot) is False
    assert router._verify_session_token_value('123.456', bot) is False


def test_configured_turnstile_accepts_only_a_valid_unexpired_session_token():
    router, bot = _router({'turnstile_site_key': 'site-key', 'turnstile_secret_key': 'test-secret'})

    assert router._verify_session_token_value(_session_token('test-secret'), bot) is True
    assert router._verify_session_token_value(_session_token('other-secret'), bot) is False
    assert router._verify_session_token_value(_session_token('test-secret', time.time() - 86401), bot) is False
