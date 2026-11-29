from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.message_policy import schema
from langbot.pkg.message_policy.runtime import MessagePolicyRuntime
from langbot.pkg.pipeline.cntfilter import entities as filter_entities
from tests.factories import group_text_query, text_query


def runtime(policy=None):
    app = SimpleNamespace(logger=Mock())
    return MessagePolicyRuntime(app, policy or schema.neutral_policy(), bot_uuid='bot-1', route_id='route-1')


@pytest.mark.parametrize(
    ('mode', 'entries', 'launcher', 'launcher_id', 'sender_id', 'allowed'),
    [
        ('whitelist', ['person_7'], 'person', 7, 9, True),
        ('whitelist', ['*_9'], 'group', 100, 9, True),
        ('blacklist', ['group_*'], 'group', 100, 9, False),
        ('blacklist', ['person_7'], 'person', 7, 9, False),
    ],
)
def test_check_access_applies_list_mode_and_wildcards(mode, entries, launcher, launcher_id, sender_id, allowed):
    policy = schema.neutral_policy()
    policy['trigger']['access-control'] = {'mode': mode, 'blacklist': [], 'whitelist': []}
    policy['trigger']['access-control'][mode] = entries

    verdict = runtime(policy).check_access(launcher, launcher_id, sender_id)

    assert verdict.allowed is allowed
    if not allowed:
        assert f'{launcher}_{launcher_id}' in verdict.console_notice


def test_attach_overlays_policy_without_mutating_pipeline_config():
    policy = schema.neutral_policy()
    policy['plugins'] = {'enable_all': False, 'plugins': [{'author': 'a', 'name': 'p'}]}
    policy['output']['misc']['at-sender'] = True
    query = text_query('hello')
    original = {'ai': {'runner': {'id': 'runner'}}, 'output': {'misc': {'remove-think': True}}}

    runtime(policy).attach(query, original)

    assert query.pipeline_config['ai'] is original['ai']
    assert query.pipeline_config['output']['misc']['remove-think'] is True
    assert query.pipeline_config['output']['misc']['at-sender'] is True
    assert query._listener_plugins == ['a/p']
    assert original == {'ai': {'runner': {'id': 'runner'}}, 'output': {'misc': {'remove-think': True}}}


@pytest.mark.asyncio
async def test_admit_rejects_access_before_rate_limit_or_filter_work():
    policy = schema.neutral_policy()
    policy['trigger']['access-control'] = {'mode': 'whitelist', 'blacklist': [], 'whitelist': ['person_1']}
    limiter = SimpleNamespace(
        would_drop=Mock(return_value=True), require_access=AsyncMock(), release_access=AsyncMock()
    )
    runtime_instance = MessagePolicyRuntime(SimpleNamespace(logger=Mock()), policy, rate_limiter=limiter)
    query = text_query('hello', sender_id=2)

    async with runtime_instance.admit(query) as dropped:
        assert dropped == 'trigger.access-control'

    limiter.require_access.assert_not_awaited()
    limiter.release_access.assert_not_awaited()


@pytest.mark.asyncio
async def test_admit_releases_rate_limit_after_filter_rejection():
    policy = schema.neutral_policy()
    policy['safety']['rate-limit']['enabled'] = True
    policy['safety']['content-filter']['check-sensitive-words'] = True
    limiter = SimpleNamespace(require_access=AsyncMock(return_value=True), release_access=AsyncMock())
    runtime_instance = MessagePolicyRuntime(SimpleNamespace(logger=Mock()), policy, rate_limiter=limiter)
    blocked = SimpleNamespace(
        name='ban-word-filter',
        enable_stages={filter_entities.EnableStage.PRE},
        process=AsyncMock(
            return_value=filter_entities.FilterResult(
                level=filter_entities.ResultLevel.BLOCK,
                replacement='blocked',
                user_notice='not allowed',
                console_notice='blocked by policy',
            )
        ),
    )
    runtime_instance.filter_chain = [blocked]
    query = text_query('secret')

    async with runtime_instance.admit(query) as dropped:
        assert dropped == 'safety.content-filter'

    assert query._policy_drop_notice == 'not allowed'
    limiter.require_access.assert_awaited_once()
    limiter.release_access.assert_awaited_once()


@pytest.mark.asyncio
async def test_filter_outbound_blocks_and_records_policy_action():
    runtime_instance = runtime()
    blocked = SimpleNamespace(
        name='content-ignore',
        enable_stages={filter_entities.EnableStage.POST},
        process=AsyncMock(
            return_value=filter_entities.FilterResult(
                level=filter_entities.ResultLevel.BLOCK,
                replacement='blocked',
                user_notice='hidden',
                console_notice='blocked',
            )
        ),
    )
    runtime_instance.filter_chain = [blocked]
    runtime_instance.record_output = AsyncMock()

    verdict = await runtime_instance.filter_outbound(text_query('reply'), 'reply')

    assert verdict.allowed is False
    assert verdict.user_notice == 'hidden'
    runtime_instance.record_output.assert_awaited_once_with(
        runtime_instance.record_output.await_args.args[0], [{'kind': 'outbound_block'}]
    )


@pytest.mark.asyncio
async def test_group_rule_match_rewrites_message_chain():
    runtime_instance = runtime()
    runtime_instance.policy['trigger']['group-respond-rules']['enabled'] = True
    replacement = text_query('rewritten').message_chain
    matcher = SimpleNamespace(match=AsyncMock(return_value=SimpleNamespace(matching=True, replacement=replacement)))
    runtime_instance.rule_matchers = [matcher]
    query = group_text_query('original')

    assert await runtime_instance.match_group_rules(query) is True
    assert str(query.message_chain) == 'rewritten'
    matcher.match.assert_awaited_once()
