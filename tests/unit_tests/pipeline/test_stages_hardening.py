from unittest.mock import Mock

import pytest

import langbot_plugin.api.entities.builtin.provider.message as provider_message

from langbot.pkg.pipeline.cntfilter.cntfilter import ContentFilterStage
from langbot.pkg.pipeline.preproc.preproc import PreProcessor
from langbot.pkg.pipeline.ratelimit.algos.fixedwin import FixedWindowAlgo
from langbot.pkg.utils import safe_regex
from tests.factories import text_query

from .outer_stage_harness import bind_policy


@pytest.mark.asyncio
async def test_fixed_window_rejects_zero_limit_without_allocating_container():
    query = text_query('hello')
    query.pipeline_config = {'safety': {'rate-limit': {'window-length': 60, 'limitation': 0, 'strategy': 'drop'}}}
    algorithm = FixedWindowAlgo(Mock())
    await algorithm.initialize()

    assert await algorithm.require_access(query, 'person', query.launcher_id) is False
    assert algorithm.containers == {}
    assert algorithm.would_drop(query) is True


def test_fixed_window_key_escapes_separator_in_tenant_identifiers():
    query = text_query('hello')
    key = FixedWindowAlgo._session_name(query, 'person', 'member:42')

    assert key.endswith('person:member%3A42')


def test_safe_regex_reuses_bounded_compiled_pattern_cache():
    safe_regex._compile.cache_clear()

    safe_regex._compile('^hello$')
    safe_regex._compile('^hello$')

    info = safe_regex._compile.cache_info()
    assert info.hits == 1
    assert info.maxsize == 256


def test_preprocessor_does_not_mutate_cached_history_messages():
    query = text_query('hello')
    image = provider_message.ContentElement.from_image_base64('data:image/png;base64,AAAA')
    original = provider_message.Message(
        role='user',
        content=[image, provider_message.ContentElement.from_text('hello')],
    )
    query.messages = [original]
    processor = PreProcessor(Mock())

    processor._strip_images_from_history(query)

    assert original.content == [image, provider_message.ContentElement.from_text('hello')]
    assert query.messages[0] is not original
    assert [item.type for item in query.messages[0].content] == ['text']


@pytest.mark.asyncio
async def test_post_content_filter_empty_response_chain_is_noop(mock_app):
    query = text_query('hello')
    await bind_policy(mock_app, query)
    query.resp_messages = []

    result = await ContentFilterStage(mock_app).process(query, 'PostContentFilterStage')

    assert result.new_query is query


def test_safe_regex_rejects_malformed_replacement_config():
    with pytest.raises(safe_regex.SafeRegexError):
        safe_regex._mask_patterns_sync(
            ['secret'],
            'secret',
            mask=None,
            mask_word='',
            timeout_seconds=1,
            max_pattern_count=10,
        )


@pytest.mark.asyncio
async def test_fixed_window_refreshes_container_ttl_after_policy_window_change():
    query = text_query('hello')
    query.pipeline_config = {'safety': {'rate-limit': {'window-length': 1, 'limitation': 2, 'strategy': 'drop'}}}
    algorithm = FixedWindowAlgo(Mock())
    await algorithm.initialize()
    await algorithm.require_access(query, 'person', query.launcher_id)
    container = next(iter(algorithm.containers.values()))
    assert container.ttl_seconds == 300

    query.pipeline_config['safety']['rate-limit']['window-length'] = 1000
    await algorithm.require_access(query, 'person', query.launcher_id)

    assert container.ttl_seconds == 2000


@pytest.mark.asyncio
async def test_banword_filter_reports_malformed_replacement_config():
    from langbot.pkg.pipeline.cntfilter.filters.banwords import BanWordFilter

    app = Mock()
    app.sensitive_meta.data = {'words': ['secret'], 'mask': None, 'mask_word': ''}
    result = await BanWordFilter(app).process(Mock(), 'secret')

    assert result.level.name == 'BLOCK'
    assert 'replacements must be strings' in result.console_notice


@pytest.mark.asyncio
async def test_response_rules_return_rewritten_chain_without_mutating_input_chain():
    from langbot.pkg.pipeline.resprule.rules.atbot import AtBotRule
    from langbot.pkg.pipeline.resprule.rules.prefix import PrefixRule
    import langbot_plugin.api.entities.builtin.platform.message as platform_message

    query = text_query('hello')
    query.adapter.bot_account_id = 'bot'
    chain = platform_message.MessageChain([platform_message.At(target='bot'), platform_message.Plain(text='! hello')])

    at_result = await AtBotRule(Mock()).match(str(chain), chain, {'at': False}, query)
    prefix_result = await PrefixRule(Mock()).match(
        str(at_result.replacement), at_result.replacement, {'prefix': ['! ']}, query
    )

    assert len(chain.root) == 2
    assert str(at_result.replacement) == '! hello'
    assert str(prefix_result.replacement) == 'hello'
