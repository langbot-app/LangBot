"""Public price lists and cost arithmetic. No key is used and no chat data is sent."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

import httpx

CACHE_SECONDS = 300
TIMEOUT_SECONDS = 10
MILLION = Decimal(1_000_000)


class CatalogError(Exception):
    """The price list could not be read."""


@dataclass(frozen=True)
class Rate:
    """USD per million tokens. ``long_from`` is where higher input rates start."""

    input: Decimal
    output: Decimal
    long_from: int | None = None


@dataclass(frozen=True)
class Source:
    label: str
    url: str
    models_page: str
    parse: Callable[[dict[str, Any]], Rate | None]


def _price(value: Any) -> Decimal:
    price = Decimal(str(value))
    # OpenRouter lists -1 for routers whose price depends on the chosen model.
    if not price.is_finite() or price < 0:
        raise ValueError('not a fixed price')
    return price


def _droprouter(row: dict[str, Any]) -> Rate | None:
    if row.get('type') != 'chat':
        return None
    tiers = row.get('long_input_pricing') or []
    return Rate(
        input=_price(row['pricing']['input_per_million']),
        output=_price(row['pricing']['output_per_million']),
        long_from=min((int(tier['from_input_tokens']) for tier in tiers), default=None),
    )


def _openrouter(row: dict[str, Any]) -> Rate | None:
    if row['architecture']['output_modalities'] != ['text']:
        return None
    return Rate(
        input=_price(row['pricing']['prompt']) * MILLION,
        output=_price(row['pricing']['completion']) * MILLION,
    )


SOURCES = {
    'droprouter': Source(
        'DropRouter', 'https://droprouter.com/v1/models', 'https://droprouter.com/models', _droprouter
    ),
    'openrouter': Source(
        'OpenRouter', 'https://openrouter.ai/api/v1/models', 'https://openrouter.ai/models', _openrouter
    ),
}
DEFAULT_SOURCE = 'droprouter'


def parse_rates(source: Source, body: bytes) -> dict[str, Rate]:
    try:
        rows = json.loads(body, parse_float=Decimal)['data']
        if not isinstance(rows, list):
            raise TypeError('data is not a list')
    except (ValueError, KeyError, TypeError) as exc:
        raise CatalogError('unexpected response') from exc
    rates = {}
    for row in rows:
        # One malformed row must not hide the other models.
        try:
            rate = source.parse(row)
            if rate is not None:
                rates[str(row['id'])] = rate
        except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
            continue
    if not rates:
        raise CatalogError('no text models with prices')
    return rates


def estimate(rate: Rate, input_tokens: int, output_tokens: int) -> Decimal:
    return (input_tokens * rate.input + output_tokens * rate.output) / MILLION


class Catalog:
    """Price lists cached for five minutes, with one download at a time per source."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._cache: dict[str, tuple[float, dict[str, Rate]]] = {}
        self._locks = {name: asyncio.Lock() for name in SOURCES}

    async def rates(self, name: str) -> dict[str, Rate]:
        async with self._locks[name]:
            cached = self._cache.get(name)
            if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
                return cached[1]
            source = SOURCES[name]
            try:
                async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, transport=self._transport) as client:
                    response = await client.get(source.url)
                    response.raise_for_status()
            except httpx.HTTPError as exc:
                raise CatalogError('request failed') from exc
            rates = parse_rates(source, response.content)
            self._cache[name] = (time.monotonic(), rates)
            return rates
