"""Mutation guards for utility and message-policy boundaries."""

import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.message_policy import schema
from langbot.pkg.message_policy.runtime import FilterVerdict, MessagePolicyRuntime
from langbot.pkg.pipeline.cntfilter import entities as filter_entities
from langbot.pkg.utils import safe_regex
from langbot.pkg.utils.funcschema import get_func_schema
from langbot.pkg.utils.outbound_url import (
    UnsafeOutboundUrlError,
    assert_safe_local_media_path,
    assert_safe_outbound_url,
)
from langbot.pkg.vector.filter_utils import normalize_filter, strip_unsupported_fields
from tests.factories import text_query


@pytest.mark.asyncio
async def test_safe_regex_distinguishes_match_and_search_and_rejects_invalid_patterns():
    assert await safe_regex.matches_any(['hello'], 'hello world', mode='match') is True
    assert await safe_regex.matches_any(['hello'], 'say hello', mode='match') is False
    assert await safe_regex.matches_any(['hello'], 'say hello', mode='search') is True

    with pytest.raises(safe_regex.SafeRegexError):
        await safe_regex.matches_any(['('], 'value')


@pytest.mark.asyncio
async def test_safe_regex_mask_payload_and_limits_are_exact():
    assert await safe_regex.mask_patterns(['secret'], 'secret secret', mask='*', mask_word='') == (
        True,
        '****** ******',
    )
    assert await safe_regex.mask_patterns(['secret'], 'secret', mask='*', mask_word='[hidden]') == (
        True,
        '[hidden]',
    )

    with pytest.raises(ValueError, match='timeout_seconds must be positive'):
        await safe_regex.matches_any([], 'value', timeout_seconds=0)
    with pytest.raises(ValueError, match='timeout_seconds must be positive'):
        await safe_regex.mask_patterns([], 'value', mask='*', mask_word='', timeout_seconds=-1)

    assert await safe_regex.mask_patterns(['z'], 'value', mask='*', mask_word='', max_pattern_count=1) == (
        False,
        'value',
    )
    with pytest.raises(safe_regex.SafeRegexLimitError):
        await safe_regex.mask_patterns(['a', 'b'], 'value', mask='*', mask_word='', max_pattern_count=1)
    with pytest.raises(safe_regex.SafeRegexLimitError):
        await safe_regex.mask_patterns(['z'], 'value', mask='x' * 65, mask_word='')


def test_outbound_url_accepts_public_literal_and_normalizes_allowed_domain_matching(monkeypatch):
    literal = 'https://8.8.8.8/assets/image.png'
    assert assert_safe_outbound_url(literal) == literal

    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))],
    )
    url = 'https://API.EXAMPLE.COM./assets/image.png'
    assert assert_safe_outbound_url(url, allowed_domains=('.example.com',)) == url

    with pytest.raises(UnsafeOutboundUrlError, match='host is not an allowed destination'):
        assert_safe_outbound_url('https://example.net/image.png', allowed_domains=('example.com',))


def test_outbound_url_and_local_path_fail_with_precise_guard_errors(monkeypatch, tmp_path):
    with pytest.raises(UnsafeOutboundUrlError, match='URL has no host'):
        assert_safe_outbound_url('http:///missing-host')

    def fail_resolution(*args, **kwargs):
        raise socket.gaierror('fixture DNS failure')

    monkeypatch.setattr(socket, 'getaddrinfo', fail_resolution)
    with pytest.raises(UnsafeOutboundUrlError, match='cannot resolve host fixture.example'):
        assert_safe_outbound_url('http://fixture.example/image.png')

    missing = Path(tmp_path) / 'missing.png'
    with pytest.raises(UnsafeOutboundUrlError, match='cannot resolve media path'):
        assert_safe_local_media_path(str(missing), allowed_roots=(str(tmp_path),))


def test_filter_normalization_preserves_operator_order_and_alias_rewrite():
    raw = {'score': {'$gt': 1, '$lte': 3}, 'tag': 'fixture'}
    assert normalize_filter(raw) == [
        ('score', '$gt', 1),
        ('score', '$lte', 3),
        ('tag', '$eq', 'fixture'),
    ]
    assert strip_unsupported_fields(
        [('uuid', '$in', ['a', 'b']), ('ignored', '$eq', 'x')],
        {'chunk_uuid'},
        field_aliases={'uuid': 'chunk_uuid'},
    ) == [('chunk_uuid', '$in', ['a', 'b'])]


def test_func_schema_returns_the_complete_public_payload():
    def fixture_function(self, query, name: str, tags: list[int], enabled: bool = False):
        """Describe the fixture function.

        Args:
            name: Fixture name.
            tags: Fixture tag identifiers.
            enabled: Whether the fixture is enabled.
        """

    assert get_func_schema(fixture_function) == {
        'function': fixture_function,
        'description': 'Describe the fixture function.',
        'parameters': {
            'type': 'object',
            'required': ['name', 'tags'],
            'properties': {
                'name': {'type': 'string', 'description': 'Fixture name.'},
                'tags': {'type': 'array', 'description': 'Fixture tag identifiers.', 'items': {'type': 'integer'}},
                'enabled': {'type': 'boolean', 'description': 'Whether the fixture is enabled.'},
            },
        },
    }


def test_func_schema_missing_docstring_raises_plain_exception():
    def undocumented(value: str):
        pass

    with pytest.raises(Exception) as raised:
        get_func_schema(undocumented)
    assert type(raised.value) is Exception
    assert str(raised.value) == 'Function undocumented has no docstring.'


@pytest.mark.asyncio
async def test_message_policy_inbound_pass_rewrites_and_block_maps_policy_item():
    app = SimpleNamespace(logger=Mock())
    runtime = MessagePolicyRuntime(app, schema.neutral_policy())
    query = text_query('fixture')

    rewrite_filter = SimpleNamespace(
        name='fixture-filter',
        enable_stages={filter_entities.EnableStage.PRE},
        process=AsyncMock(
            return_value=filter_entities.FilterResult(
                level=filter_entities.ResultLevel.PASS,
                replacement='rewritten',
                user_notice='',
                console_notice='',
            )
        ),
    )
    runtime.filter_chain = [rewrite_filter]
    assert await runtime.filter_inbound(query, 'fixture') == FilterVerdict(
        allowed=True,
        text='rewritten',
        rewritten=True,
    )

    block_filter = SimpleNamespace(
        name='content-ignore',
        enable_stages={filter_entities.EnableStage.PRE},
        process=AsyncMock(
            return_value=filter_entities.FilterResult(
                level=filter_entities.ResultLevel.BLOCK,
                replacement='',
                user_notice='ignored',
                console_notice='fixture block',
            )
        ),
    )
    runtime.filter_chain = [block_filter]
    assert await runtime.filter_inbound(query, 'fixture') == FilterVerdict(
        allowed=False,
        user_notice='ignored',
        console_notice='fixture block',
        policy_item='trigger.ignore-rules',
    )

    assert await runtime.filter_inbound(query, '  ') == FilterVerdict(allowed=True)


@pytest.mark.asyncio
async def test_message_policy_outbound_masked_text_passes_with_exact_rewrite():
    runtime = MessagePolicyRuntime(SimpleNamespace(logger=Mock()), schema.neutral_policy())
    masked = SimpleNamespace(
        name='fixture-filter',
        enable_stages={filter_entities.EnableStage.POST},
        process=AsyncMock(
            return_value=filter_entities.FilterResult(
                level=filter_entities.ResultLevel.MASKED,
                replacement='masked fixture',
                user_notice='ignored for outbound pass',
                console_notice='',
            )
        ),
    )
    runtime.filter_chain = [masked]

    assert await runtime.filter_outbound(text_query('fixture'), '  original fixture  ') == FilterVerdict(
        allowed=True,
        text='masked fixture',
        rewritten=True,
    )
