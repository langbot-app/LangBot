"""
Unit tests for ContentFilterStage (cntfilter) pipeline stage.

Tests cover:
- Pre-filter behavior (income message filtering)
- Post-filter behavior (output message filtering)
- Content ignore rules (prefix/regexp)
- Pass/Block/Masked result handling
- CONTINUE/INTERRUPT flow control
"""

from __future__ import annotations

import datetime

import pytest
from unittest.mock import Mock
from importlib import import_module

from tests.factories import (
    FakeApp,
    text_query,
    image_query,
)

import langbot_plugin.api.entities.builtin.provider.message as provider_message
import langbot_plugin.api.entities.builtin.platform.message as platform_message

from .outer_stage_harness import bind_policy


def get_cntfilter_module():
    """Lazy import to avoid circular import issues."""
    # Import pipelinemgr first to trigger stage registration
    import_module('langbot.pkg.pipeline.pipelinemgr')
    return import_module('langbot.pkg.pipeline.cntfilter.cntfilter')


def get_filter_module():
    """Lazy import for filter base."""
    return import_module('langbot.pkg.pipeline.cntfilter.filter')


def get_entities_module():
    """Lazy import for pipeline entities."""
    return import_module('langbot.pkg.pipeline.entities')


def get_filter_entities_module():
    """Lazy import for filter entities."""
    return import_module('langbot.pkg.pipeline.cntfilter.entities')


def make_pipeline_config(**overrides):
    """Create a pipeline config with defaults for content filter tests."""
    base_config = {
        'safety': {
            'content-filter': {
                'check-sensitive-words': False,
                'scope': 'both',
            }
        },
        'trigger': {
            'ignore-rules': {
                'prefix': [],
                'regexp': [],
            }
        },
    }
    # Deep merge for nested dicts
    for key, value in overrides.items():
        if key in base_config and isinstance(base_config[key], dict) and isinstance(value, dict):
            for sub_key, sub_value in value.items():
                if (
                    sub_key in base_config[key]
                    and isinstance(base_config[key][sub_key], dict)
                    and isinstance(sub_value, dict)
                ):
                    base_config[key][sub_key].update(sub_value)
                else:
                    base_config[key][sub_key] = sub_value
        else:
            base_config[key] = value
    return base_config


class TestContentFilterChain:
    """The filters a message policy compiles from its content-filter settings."""

    @pytest.mark.asyncio
    async def test_basic_filters(self):
        """Ignore rules are always part of the chain."""
        app = FakeApp()
        query = text_query('hello')

        policy = await bind_policy(app, query, make_pipeline_config())

        assert [filter_impl.name for filter_impl in policy.filter_chain] == ['content-ignore']

    @pytest.mark.asyncio
    async def test_sensitive_words_add_the_ban_word_filter(self):
        """Checking sensitive words adds ban-word-filter to the chain."""
        app = FakeApp()
        app.sensitive_meta = Mock()
        app.sensitive_meta.data = {
            'words': [],
            'mask': '*',
            'mask_word': '',
        }
        query = text_query('hello')

        policy = await bind_policy(
            app,
            query,
            make_pipeline_config(
                safety={
                    'content-filter': {
                        'check-sensitive-words': True,
                    }
                }
            ),
        )

        assert [filter_impl.name for filter_impl in policy.filter_chain] == [
            'content-ignore',
            'ban-word-filter',
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('keep_names', 'check_sensitive_words', 'expected_missing'),
        [
            ((), False, 'content-ignore'),
            (('content-ignore',), True, 'ban-word-filter'),
            ((), True, 'content-ignore, ban-word-filter'),
        ],
    )
    async def test_missing_required_filter_raises(
        self,
        monkeypatch,
        keep_names,
        check_sensitive_words,
        expected_missing,
    ):
        """Missing a required content filter must fail fast instead of failing open."""
        get_cntfilter_module()
        filter_model = get_filter_module()
        monkeypatch.setattr(
            filter_model,
            'preregistered_filters',
            [cls for cls in filter_model.preregistered_filters if cls.name in keep_names],
        )

        app = FakeApp()
        query = text_query('hello')
        config = make_pipeline_config(
            safety={
                'content-filter': {
                    'check-sensitive-words': check_sensitive_words,
                }
            }
        )

        with pytest.raises(ValueError, match=f'Content filter not found: {expected_missing}'):
            await bind_policy(app, query, config)

    @pytest.mark.asyncio
    async def test_ignore_rule_runs_before_ban_word_filter_regardless_of_registration_order(self, monkeypatch):
        """content-ignore always precedes ban-word-filter so ignored messages drop silently."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()
        filter_model = get_filter_module()

        by_name = {cls.name: cls for cls in filter_model.preregistered_filters}
        monkeypatch.setattr(
            filter_model,
            'preregistered_filters',
            [by_name['ban-word-filter'], by_name['content-ignore']],
        )

        app = FakeApp()
        app.sensitive_meta = Mock()
        app.sensitive_meta.data = {
            'words': ['badword'],
            'mask': '*',
            'mask_word': '',
        }
        stage = cntfilter.ContentFilterStage(app)
        pipeline_config = make_pipeline_config(
            safety={
                'content-filter': {
                    'check-sensitive-words': True,
                    'scope': 'both',
                }
            },
            trigger={
                'ignore-rules': {
                    'prefix': ['/ignore'],
                    'regexp': [],
                }
            },
        )
        await stage.initialize(pipeline_config)

        query = text_query('/ignore badword')
        query.pipeline_config = pipeline_config
        policy = await bind_policy(app, query)

        assert [filter_impl.name for filter_impl in policy.filter_chain] == [
            'content-ignore',
            'ban-word-filter',
        ]

        result = await stage.process(query, 'PreContentFilterStage')

        assert result.result_type == entities.ResultType.INTERRUPT
        assert result.user_notice == ''
        assert query.variables['_policy_filter_item'] == 'trigger.ignore-rules'


class TestPreContentFilter:
    """Tests for PreContentFilterStage (income message filtering)."""

    @pytest.mark.asyncio
    async def test_normal_text_continues(self):
        """Normal text message should continue pipeline."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config()

        await stage.initialize(pipeline_config)

        query = text_query('hello world')
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)

        result = await stage.process(query, 'PreContentFilterStage')

        assert result.result_type == entities.ResultType.CONTINUE
        assert result.new_query is not None

    @pytest.mark.asyncio
    async def test_empty_text_continues(self):
        """Empty text message should continue pipeline."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config()

        await stage.initialize(pipeline_config)

        # Empty message chain
        query = text_query('')
        query.message_chain = platform_message.MessageChain([])
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)

        result = await stage.process(query, 'PreContentFilterStage')

        # Empty messages should continue
        assert result.result_type == entities.ResultType.CONTINUE

    @pytest.mark.asyncio
    async def test_whitespace_only_continues(self):
        """Whitespace-only message should continue pipeline."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config()

        await stage.initialize(pipeline_config)

        query = text_query('   ')  # Only whitespace
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)

        result = await stage.process(query, 'PreContentFilterStage')

        # Whitespace-only should continue (stripped becomes empty)
        assert result.result_type == entities.ResultType.CONTINUE

    @pytest.mark.asyncio
    async def test_pass_without_rewrite_preserves_source_and_whitespace(self):
        """A passing filter must not replace the original message chain."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)
        pipeline_config = make_pipeline_config()
        await stage.initialize(pipeline_config)

        query = text_query('hello')
        query.pipeline_config = pipeline_config
        query.message_chain = platform_message.MessageChain(
            [
                platform_message.Source(id='platform-msg-1', time=datetime.datetime(2026, 1, 1)),
                platform_message.Plain(text='  hello  '),
            ]
        )
        original_chain = query.message_chain.model_copy(deep=True)
        await bind_policy(app, query)

        result = await stage.process(query, 'PreContentFilterStage')

        assert result.result_type == entities.ResultType.CONTINUE
        assert query.message_chain == original_chain
        assert query.message_chain.message_id == 'platform-msg-1'
        assert str(query.message_chain) == '  hello  '

    @pytest.mark.asyncio
    async def test_non_text_component_continues(self):
        """Message with non-text components should continue (skip filter)."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config()

        await stage.initialize(pipeline_config)

        # Image message (non-text)
        query = image_query()
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)

        result = await stage.process(query, 'PreContentFilterStage')

        # Non-text messages should continue (skip filter)
        assert result.result_type == entities.ResultType.CONTINUE

    @pytest.mark.asyncio
    async def test_output_scope_skip_pre_filter(self):
        """scope=output-msg should skip pre-filter."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config(
            safety={
                'content-filter': {
                    'scope': 'output-msg',  # Only check output
                }
            }
        )

        await stage.initialize(pipeline_config)

        query = text_query('hello world')
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)

        result = await stage.process(query, 'PreContentFilterStage')

        # Should continue without filtering
        assert result.result_type == entities.ResultType.CONTINUE


class TestContentIgnoreFilter:
    """Tests for content-ignore filter rules."""

    @pytest.mark.asyncio
    async def test_prefix_rule_blocks(self):
        """Message matching prefix ignore rule should be blocked."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config(
            trigger={
                'ignore-rules': {
                    'prefix': ['/help', '/ping'],
                    'regexp': [],
                }
            }
        )

        await stage.initialize(pipeline_config)

        query = text_query('/help me')
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)

        result = await stage.process(query, 'PreContentFilterStage')

        # Should be interrupted due to prefix rule
        assert result.result_type == entities.ResultType.INTERRUPT

    @pytest.mark.asyncio
    async def test_regexp_rule_blocks(self):
        """Message matching regexp ignore rule should be blocked."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config(
            trigger={
                'ignore-rules': {
                    'prefix': [],
                    'regexp': ['^http://.*', r'\d{10}'],
                }
            }
        )

        await stage.initialize(pipeline_config)

        query = text_query('http://example.com')
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)

        result = await stage.process(query, 'PreContentFilterStage')

        # Should be interrupted due to regexp rule
        assert result.result_type == entities.ResultType.INTERRUPT

    @pytest.mark.asyncio
    async def test_no_rule_match_continues(self):
        """Message not matching any rule should continue."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config(
            trigger={
                'ignore-rules': {
                    'prefix': ['/help', '/ping'],
                    'regexp': ['^http://.*'],
                }
            }
        )

        await stage.initialize(pipeline_config)

        query = text_query('normal message')
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)

        result = await stage.process(query, 'PreContentFilterStage')

        # Should continue (no rule match)
        assert result.result_type == entities.ResultType.CONTINUE

    @pytest.mark.asyncio
    async def test_empty_rules_continues(self):
        """Empty ignore rules should not block any message."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config()

        await stage.initialize(pipeline_config)

        query = text_query('/help me')
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)

        result = await stage.process(query, 'PreContentFilterStage')

        # Should continue (empty rules)
        assert result.result_type == entities.ResultType.CONTINUE


class TestPostContentFilter:
    """Tests for PostContentFilterStage (output message filtering)."""

    @pytest.mark.asyncio
    async def test_normal_response_continues(self):
        """Normal response message should continue pipeline."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config()

        await stage.initialize(pipeline_config)

        query = text_query('hello')
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)
        # Add a response message
        query.resp_messages = [provider_message.Message(role='assistant', content='Hello back!')]

        result = await stage.process(query, 'PostContentFilterStage')

        assert result.result_type == entities.ResultType.CONTINUE

    @pytest.mark.asyncio
    async def test_income_scope_skip_post_filter(self):
        """scope=income-msg should skip post-filter."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config(
            safety={
                'content-filter': {
                    'scope': 'income-msg',  # Only check income
                }
            }
        )

        await stage.initialize(pipeline_config)

        query = text_query('hello')
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)
        query.resp_messages = [provider_message.Message(role='assistant', content='Response')]

        result = await stage.process(query, 'PostContentFilterStage')

        # Should continue without filtering
        assert result.result_type == entities.ResultType.CONTINUE

    @pytest.mark.asyncio
    async def test_non_string_content_continues(self):
        """Non-string content should continue (skip filter)."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config()

        await stage.initialize(pipeline_config)

        query = text_query('hello')
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)
        # Non-string content - use model_construct to bypass validation
        # The actual content type could be a list of ContentElement objects
        non_string_msg = provider_message.Message.model_construct(
            role='assistant',
            content=[Mock()],  # Mock content element
        )
        query.resp_messages = [non_string_msg]

        result = await stage.process(query, 'PostContentFilterStage')

        # Should continue (skip filter for non-string)
        assert result.result_type == entities.ResultType.CONTINUE

    @pytest.mark.asyncio
    async def test_empty_response_continues(self):
        """Empty response should continue pipeline."""
        cntfilter = get_cntfilter_module()
        entities = get_entities_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config()

        await stage.initialize(pipeline_config)

        query = text_query('hello')
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)
        query.resp_messages = [provider_message.Message(role='assistant', content='')]

        result = await stage.process(query, 'PostContentFilterStage')

        assert result.result_type == entities.ResultType.CONTINUE


class TestContentFilterStageInvalidName:
    """Tests for invalid stage_inst_name handling."""

    @pytest.mark.asyncio
    async def test_unknown_stage_name_raises(self):
        """Unknown stage_inst_name should raise ValueError."""
        cntfilter = get_cntfilter_module()

        app = FakeApp()
        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config()

        await stage.initialize(pipeline_config)

        query = text_query('hello')
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)

        with pytest.raises(ValueError, match='未知的 stage_inst_name'):
            await stage.process(query, 'UnknownStage')


class TestContentIgnoreFilterDirect:
    """Direct tests for ContentIgnore filter."""

    @pytest.mark.asyncio
    async def test_content_ignore_pass(self):
        """ContentIgnore should PASS for non-matching messages."""
        cntfilter = get_cntfilter_module()

        app = FakeApp()

        stage = cntfilter.ContentFilterStage(app)

        pipeline_config = make_pipeline_config(
            trigger={
                'ignore-rules': {
                    'prefix': ['/test'],
                    'regexp': [],
                }
            }
        )

        await stage.initialize(pipeline_config)

        query = text_query('normal message without prefix')
        query.pipeline_config = pipeline_config
        await bind_policy(app, query)

        result = await stage.process(query, 'PreContentFilterStage')

        assert result.result_type == cntfilter.entities.ResultType.CONTINUE
