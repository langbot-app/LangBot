from __future__ import annotations

import asyncio
import json
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pricing  # noqa: E402
from components.commands.modelbudget import HELP, ModelBudgetCommand, format_usd  # noqa: E402
from main import ModelBudget  # noqa: E402

DROPROUTER = {
    'data': [
        {'id': 'gpt-4o-mini', 'type': 'chat', 'pricing': {'input_per_million': 0.1, 'output_per_million': 0.4}},
        {
            'id': 'long-model',
            'type': 'chat',
            'pricing': {'input_per_million': 1, 'output_per_million': 2},
            'long_input_pricing': [{'from_input_tokens': 272000, 'input_per_million': 2, 'output_per_million': 3}],
        },
        {'id': 'image-model', 'type': 'image', 'pricing': {'per_image': 0.01}},
        {'id': 'broken-model', 'type': 'chat', 'pricing': None},
    ]
}
OPENROUTER = {
    'data': [
        {
            'id': 'openai/gpt-4o-mini',
            'architecture': {'output_modalities': ['text']},
            'pricing': {'prompt': '0.00000015', 'completion': '0.0000006'},
        },
        {
            'id': 'openrouter/auto',
            'architecture': {'output_modalities': ['text']},
            'pricing': {'prompt': '-1', 'completion': '-1'},
        },
    ]
}


def make(handler=None):
    """One plugin object graph, with the config chosen per call as in shared placement."""
    requests = []

    async def default(request):
        requests.append(request)
        await asyncio.sleep(0)
        return httpx.Response(200, json=OPENROUTER if 'openrouter' in request.url.host else DROPROUTER)

    plugin = ModelBudget()
    plugin.catalog = pricing.Catalog(httpx.MockTransport(handler or default))
    command = ModelBudgetCommand()
    command.plugin = SimpleNamespace(catalog=plugin.catalog, get_source=lambda: 'droprouter')
    return command, requests


async def run(command, *params):
    context = SimpleNamespace(crt_params=list(params), crt_command='modelbudget')
    context.shift = lambda: setattr(context, 'crt_command', '')
    return [item.text async for item in command._execute(context)]


@pytest.mark.asyncio
async def test_estimate_through_the_sdk_dispatcher():
    command, requests = make()
    [text] = await run(command, 'gpt-4o-mini', '1000000', '200000')
    assert text.startswith('gpt-4o-mini: $0.18\n')
    assert 'Source: DropRouter' in text
    # Nothing about the chat or the question leaves the bot.
    assert str(requests[0].url) == 'https://droprouter.com/v1/models'
    assert requests[0].content == b'' and 'authorization' not in requests[0].headers


@pytest.mark.asyncio
async def test_no_arguments_shows_usage():
    command, requests = make()
    assert await run(command) == [HELP]
    assert await run(command, 'gpt-4o-mini', '1') == [HELP]
    assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize('count', ['-1', '1.5', '1,000', 'abc', '²', '9' * 16])
async def test_invalid_counts_are_rejected(count):
    command, requests = make()
    [text] = await run(command, 'gpt-4o-mini', count, '1')
    assert text.startswith('Token counts must be')
    assert requests == []


@pytest.mark.asyncio
async def test_unknown_and_non_text_models():
    command, _ = make()
    [text] = await run(command, 'gpt-4o-mni', '1', '1')
    assert 'Unknown text model' in text and 'Similar: gpt-4o-mini' in text
    for model in ('image-model', 'broken-model'):
        [text] = await run(command, model, '1', '1')
        assert 'Unknown text model' in text


@pytest.mark.asyncio
async def test_long_input_price_is_mentioned():
    command, _ = make()
    [text] = await run(command, 'long-model', '300000', '0')
    assert text.startswith('long-model: $0.30\n') and 'from 272,000 input tokens cost more' in text


@pytest.mark.asyncio
async def test_two_installations_share_one_object_graph():
    command, requests = make()
    [first] = await run(command, 'gpt-4o-mini', '1000000', '0')
    command.plugin.get_source = lambda: 'openrouter'
    [second] = await run(command, 'openai/gpt-4o-mini', '1000000', '0')
    [router] = await run(command, 'openrouter/auto', '1', '1')
    assert '$0.10' in first and 'DropRouter' in first
    assert '$0.15' in second and 'OpenRouter' in second
    assert 'Unknown text model' in router
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_source_is_read_from_each_invocation(monkeypatch):
    plugin = ModelBudget()
    config = {}
    monkeypatch.setattr(ModelBudget, 'get_config', lambda self: config)
    assert plugin.get_source() == 'droprouter'
    config['source'] = 'openrouter'
    assert plugin.get_source() == 'openrouter'
    config['source'] = 'other'
    assert plugin.get_source() == 'droprouter'


@pytest.mark.asyncio
async def test_cache_shares_downloads_and_expires(monkeypatch):
    command, requests = make()
    await asyncio.gather(*(run(command, 'gpt-4o-mini', '1', '1') for _ in range(5)))
    assert len(requests) == 1
    now = pricing.time.monotonic()
    monkeypatch.setattr(pricing.time, 'monotonic', lambda: now + pricing.CACHE_SECONDS + 1)
    await run(command, 'gpt-4o-mini', '1', '1')
    assert len(requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'reply',
    [
        httpx.Response(503),
        httpx.Response(200, text='<html>'),
        httpx.Response(200, content=json.dumps({'data': None})),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={'data': []}),
        httpx.ConnectTimeout('slow'),
    ],
)
async def test_source_failures_are_friendly_and_not_cached(reply):
    replies = [reply, httpx.Response(200, json=DROPROUTER)]

    def handler(request):
        current = replies.pop(0)
        if isinstance(current, Exception):
            raise current
        return current

    command, _ = make(handler)
    assert await run(command, 'gpt-4o-mini', '1', '1') == [
        'DropRouter prices are not available right now. Try again later.'
    ]
    [text] = await run(command, 'gpt-4o-mini', '1000000', '0')
    assert '$0.10' in text


def test_format_usd():
    assert format_usd(Decimal(0)) == '$0.00'
    assert format_usd(Decimal('1234.5')) == '$1,234.50'
    assert format_usd(Decimal('0.0315')) == '$0.0315'
    assert format_usd(Decimal('0.000000001')) == 'less than $0.00000001'
