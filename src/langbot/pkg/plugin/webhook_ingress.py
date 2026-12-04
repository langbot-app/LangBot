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
