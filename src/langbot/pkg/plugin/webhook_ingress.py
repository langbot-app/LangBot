"""Admission and response policy for public plugin Webhook requests."""

from __future__ import annotations

import contextlib
import re
import time
import typing
from collections.abc import Iterator, Mapping

WEBHOOK_NAME_PATTERN = re.compile(r'[A-Za-z0-9_.-]{1,128}')

# Requests for installations this process does not know share one bucket, so
# guessing UUIDs cannot grow the table or turn into unbounded database reads.
UNRESOLVED_INSTALLATION = 'unresolved'

_RESPONSE_HEADERS = frozenset(
    {'content-type', 'content-language', 'cache-control', 'etag', 'retry-after', 'allow', 'www-authenticate'}
)
_RESPONSE_HEADER_PREFIXES = ('x-', 'webhook-')
# Instructions to a reverse proxy, or browser policy owned by LangBot.
_BLOCKED_RESPONSE_PREFIXES = (
    'x-accel-',
    'x-sendfile',
    'x-lighttpd-',
    'x-litespeed-',
    'x-content-type-options',
    'x-frame-options',
    'x-xss-protection',
)
# The response is authored by a plugin but shares LangBot's origin, where the
# WebUI keeps its session. An opaque, script-less sandbox keeps it inert.
_FORCED_RESPONSE_HEADERS = {
    'Content-Security-Policy': "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:",
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
}


class WebhookRateLimitError(Exception):
    """The installation exceeded its public request allowance."""


class WebhookAdmission:
    """Per-installation token bucket plus in-flight cap, local to one process."""

    def __init__(
        self,
        *,
        rate: float = 10.0,
        burst: int = 60,
        max_in_flight: int = 16,
        clock: typing.Callable[[], float] = time.monotonic,
    ) -> None:
        self._rate = rate
        self._burst = float(burst)
        self._max_in_flight = max_in_flight
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}
        self._in_flight: dict[str, int] = {}

    @contextlib.contextmanager
    def admit(self, key: str) -> Iterator[None]:
        now = self._clock()
        if len(self._buckets) > 4096:
            full_after = self._burst / self._rate
            self._buckets = {k: v for k, v in self._buckets.items() if now - v[1] < full_after}
        tokens, updated = self._buckets.get(key, (self._burst, now))
        tokens = min(self._burst, tokens + (now - updated) * self._rate)
        active = self._in_flight.get(key, 0)
        if tokens < 1 or active >= self._max_in_flight:
            self._buckets[key] = (tokens, now)
            raise WebhookRateLimitError(key)
        self._buckets[key] = (tokens - 1, now)
        self._in_flight[key] = active + 1
        try:
            yield
        finally:
            remaining = self._in_flight[key] - 1
            if remaining:
                self._in_flight[key] = remaining
            else:
                del self._in_flight[key]


def safe_response_headers(headers: Mapping[str, typing.Any]) -> dict[str, str]:
    """Keep the headers a webhook caller needs and force browser isolation."""

    safe: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        name, value = str(raw_name).lower(), str(raw_value)
        if re.fullmatch(r'[a-z0-9-]+', name) is None or not value.isprintable() or not value.isascii():
            continue
        if name.startswith(_BLOCKED_RESPONSE_PREFIXES):
            continue
        if name in _RESPONSE_HEADERS or name.startswith(_RESPONSE_HEADER_PREFIXES):
            safe[name] = value
    safe.setdefault('content-type', 'application/octet-stream')
    return {**safe, **_FORCED_RESPONSE_HEADERS}


# HTTP status and caller-visible message for each dispatch error code.
WEBHOOK_ERROR_RESPONSES: dict[str, tuple[int, str]] = {
    'webhook_not_found': (404, 'Webhook not found'),
    'plugin_not_found': (404, 'Webhook not found'),
    'plugin_disabled': (403, 'Plugin is disabled'),
    'plugin_runtime_unavailable': (503, 'Plugin runtime is unavailable'),
    'plugin_not_connected': (503, 'Plugin is not running'),
    'webhook_not_initialized': (503, 'Plugin is not running'),
    'webhook_timeout': (504, 'Plugin webhook timed out'),
    'webhook_handler_failed': (502, 'Plugin webhook failed'),
}

WEBHOOK_DELIVERY_EVENT_TYPE = 'plugin.webhook.received'
WEBHOOK_DELIVERY_SOURCE = 'plugin_webhook'

# Request headers worth keeping in a delivery record. Credentials, signatures
# and cookies never leave the request.
_RECORDED_REQUEST_HEADERS = frozenset({'content-type', 'content-length', 'user-agent'})
_RECORDED_REQUEST_HEADER_SUFFIXES = ('-event', '-event-type', '-delivery', '-request-id')
_SECRET_HEADER_HINTS = ('auth', 'token', 'secret', 'signature', 'sign', 'key', 'cookie', 'password', 'session')
_TEXT_CONTENT_TYPES = ('json', 'text/', 'xml', 'x-www-form-urlencoded')
WEBHOOK_BODY_PREVIEW_BYTES = 4096
MASKED_VALUE = '***'


def webhook_error_status(code: str) -> int:
    return WEBHOOK_ERROR_RESPONSES.get(code, WEBHOOK_ERROR_RESPONSES['webhook_handler_failed'])[0]


def _recorded_header(name: str) -> bool:
    if any(hint in name for hint in _SECRET_HEADER_HINTS):
        return False
    return name in _RECORDED_REQUEST_HEADERS or name.endswith(_RECORDED_REQUEST_HEADER_SUFFIXES)


def webhook_request_preview(request: Mapping[str, typing.Any], body: bytes) -> dict[str, typing.Any]:
    """A delivery record of one request that keeps no credentials.

    Header values outside a small allowlist, every query value and non-text
    bodies are dropped; text bodies are truncated.
    """
    headers = {
        str(name).lower(): str(value)
        for name, value in (request.get('headers') or {}).items()
        if _recorded_header(str(name).lower())
    }
    content_type = str((request.get('headers') or {}).get('content-type') or '')
    preview: dict[str, typing.Any] = {
        'method': request.get('method'),
        'path': request.get('path') or '',
        'query': {str(key): MASKED_VALUE for key in (request.get('query') or {})},
        'headers': headers,
        'body_bytes': len(body),
    }
    if body and any(kind in content_type.lower() for kind in _TEXT_CONTENT_TYPES):
        text = body[:WEBHOOK_BODY_PREVIEW_BYTES].decode('utf-8', errors='replace')
        preview['body'] = text
        preview['body_truncated'] = len(body) > WEBHOOK_BODY_PREVIEW_BYTES
    return preview


class WebhookDeliveryTracker:
    """Deliveries whose plugin handler is still running, per installation.

    A plugin's ``send_message`` carries no webhook identity, so a send is only
    attributed to a delivery when exactly one is in flight for that
    installation. Attribution is for monitoring only.
    """

    def __init__(self) -> None:
        self._active: dict[str, list[str]] = {}

    @contextlib.contextmanager
    def track(self, installation_uuid: str, delivery_id: str) -> Iterator[None]:
        self._active.setdefault(installation_uuid, []).append(delivery_id)
        try:
            yield
        finally:
            active = self._active.get(installation_uuid, [])
            if delivery_id in active:
                active.remove(delivery_id)
            if not active:
                self._active.pop(installation_uuid, None)

    def sole_delivery(self, installation_uuid: str) -> str | None:
        active = self._active.get(installation_uuid) or []
        return active[0] if len(active) == 1 else None
