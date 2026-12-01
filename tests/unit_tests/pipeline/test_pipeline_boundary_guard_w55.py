"""Mutation guards for pipeline command, access, filter, and rate boundaries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import langbot.pkg.pipeline.ratelimit.algos.fixedwin as fixedwin
from langbot.pkg.pipeline import entities
from langbot.pkg.pipeline.bansess.bansess import BanSessionCheckStage
from langbot.pkg.pipeline.cntfilter import entities as filter_entities
from langbot.pkg.pipeline.cntfilter.filters.banwords import BanWordFilter
from langbot.pkg.pipeline.command_text import (
    command_name_from_chain,
    command_text_from_chain,
    strip_command_prefix,
)
from langbot.pkg.pipeline.ratelimit.algos.fixedwin import FixedWindowAlgo, _window_seconds
from langbot.pkg.utils.safe_regex import SafeRegexError
from langbot_plugin.api.entities.builtin.platform.message import At, MessageChain, Plain, Source
from tests.factories import text_query


def test_command_text_uses_only_text_components_and_exact_prefix_fallbacks():
    chain = MessageChain([Source(id='fixture-message', time=0), At(target='test-user'), Plain(text=' !RUN arg')])
    assert command_text_from_chain(chain) == '!RUN arg'
    assert command_name_from_chain(chain, ['#', '!']) == 'run'
    assert command_name_from_chain(chain, ['/']) is None

    assert command_text_from_chain(None) == ''
    assert strip_command_prefix('plain text', []) == 'lain text'
    assert strip_command_prefix('', []) == ''


def test_command_text_concatenates_adjacent_plain_components_without_spacing():
    chain = MessageChain([Plain(text='!'), Plain(text='Li'), Plain(text='st now')])
    assert command_text_from_chain(chain) == '!List now'
    assert command_name_from_chain(chain, ['!']) == 'list'


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [(0, 1), (-5, 1), (None, 1), ('invalid', 1), (2.9, 2), ('3', 3)],
)
def test_fixed_window_normalizes_legacy_window_lengths(raw, expected):
    assert _window_seconds({'window-length': raw}) == expected


@pytest.mark.asyncio
async def test_fixed_window_enforces_exact_limit_and_would_drop_boundary(monkeypatch):
    query = text_query('fixture')
    query.pipeline_config = {
        'safety': {'rate-limit': {'window-length': 0, 'limitation': 1, 'strategy': 'drop'}}
    }
    algorithm = FixedWindowAlgo(SimpleNamespace())
    await algorithm.initialize()
    monkeypatch.setattr(fixedwin.time, 'time', lambda: 100.5)

    assert await algorithm.require_access(query, query.launcher_type.value, query.launcher_id) is True
    assert await algorithm.require_access(query, query.launcher_type.value, query.launcher_id) is False
    assert algorithm.would_drop(query) is True


@pytest.mark.asyncio
async def test_fixed_window_keeps_sessions_for_different_bots_separate():
    first = text_query('fixture')
    second = text_query('fixture')
    second.bot_uuid = 'other-test-bot'
    if getattr(second, '_execution_context', None) is not None:
        import dataclasses
        second._execution_context = dataclasses.replace(second._execution_context, bot_uuid='other-test-bot')
    for query in (first, second):
        query.pipeline_config = {
            'safety': {'rate-limit': {'window-length': 60, 'limitation': 1, 'strategy': 'drop'}}
        }

    algorithm = FixedWindowAlgo(SimpleNamespace())
    await algorithm.initialize()
    assert await algorithm.require_access(first, 'person', 'same-user') is True
    assert await algorithm.require_access(second, 'person', 'same-user') is True
    assert len(algorithm.containers) == 2


@pytest.mark.asyncio
async def test_ban_word_filter_returns_exact_masked_and_block_payloads(monkeypatch):
    app = SimpleNamespace(sensitive_meta=SimpleNamespace(data={'words': ['secret'], 'mask': '*', 'mask_word': ''}))
    query = text_query('fixture')
    filter_instance = BanWordFilter(app)

    masked = await filter_instance.process(query, 'a secret')
    assert masked.level is filter_entities.ResultLevel.MASKED
    assert masked.replacement == 'a ******'
    assert masked.user_notice == 'Your message contains inappropriate content. Please revise it.'
    assert masked.console_notice == ''

    monkeypatch.setattr(
        'langbot.pkg.pipeline.cntfilter.filters.banwords.mask_patterns',
        AsyncMock(side_effect=SafeRegexError('fixture regex failure')),
    )
    blocked = await filter_instance.process(query, 'a secret')
    assert blocked.level is filter_entities.ResultLevel.BLOCK
    assert blocked.replacement == ''
    assert blocked.user_notice == 'Content checking failed. Please contact the administrator.'
    assert blocked.console_notice == 'Sensitive-word regex rejected: fixture regex failure'


@pytest.mark.asyncio
async def test_ban_session_stage_preserves_query_and_console_notice():
    query = text_query('fixture')
    verdict = SimpleNamespace(allowed=False, console_notice='fixture access denied')
    policy = SimpleNamespace(check_access=Mock(return_value=verdict))
    app = SimpleNamespace(message_policy_mgr=SimpleNamespace(for_query=AsyncMock(return_value=policy)))

    result = await BanSessionCheckStage(app).process(query, 'BanSessionCheckStage')

    assert result.result_type is entities.ResultType.INTERRUPT
    assert result.new_query is query
    assert result.console_notice == 'fixture access denied'
    assert result.user_notice == []
