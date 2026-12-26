"""Route inheritance, admission order and stored-policy coercion properties."""

import copy

from hypothesis import given, strategies as st
import pytest

from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain, Quote

from langbot.pkg.message_policy import schema
from langbot.pkg.message_policy.runtime import MessagePolicyRuntime
from langbot.pkg.pipeline.resprule.rules.prefix import PrefixRule
from tests.factories import group_text_query, text_query


entries = st.lists(
    st.sampled_from(['group_*', 'person_*', '*_2', 'group_1', 'person_2', 'group_10', '2', '']), max_size=5
)
access_policy = st.fixed_dictionaries(
    {}, optional={'mode': st.sampled_from(['whitelist', 'blacklist']), 'whitelist': entries, 'blacklist': entries}
)


@pytest.mark.asyncio
@given(
    bot_access=access_policy,
    route_access=access_policy,
    group=st.booleans(),
    enabled=st.booleans(),
    prefix=st.sampled_from(['!', '?']),
    bypass=st.booleans(),
)
async def test_route_admission_matches_effective_list_and_group_trigger(
    bot_access, route_access, group, enabled, prefix, bypass
):
    bot = {'trigger': {'access-control': bot_access, 'group-respond-rules': {'enabled': enabled, 'prefix': ['!']}}}
    route = {'trigger': {'access-control': route_access, 'group-respond-rules': {'prefix': [prefix]}}}
    before = copy.deepcopy((bot, route))
    runtime = MessagePolicyRuntime(None, schema.resolve_policy(bot, route))
    runtime.rule_matchers = [PrefixRule(None)]
    message = '!question'
    query = group_text_query(message, group_id=1, sender_id=2) if group else text_query(message, sender_id=2)
    mode = route_access.get('mode', bot_access.get('mode', 'blacklist'))
    active = route_access.get(mode, bot_access.get(mode, []))
    matches = {'group_*', 'group_1', '*_2'} if group else {'person_*', 'person_2', '*_2'}
    admitted = bool(matches.intersection(active)) == (mode == 'whitelist')
    needs_prefix = group and enabled and not bypass
    expected = None
    if not admitted:
        expected = 'trigger.access-control'
    elif needs_prefix and prefix != '!':
        expected = 'trigger.group-respond-rules'
    async with runtime.admit(query, skip_group_rules=bypass) as reason:
        assert reason == expected
    assert str(query.message_chain) == ('question' if admitted and needs_prefix and prefix == '!' else message)
    assert (bot, route) == before


json_scalar = st.none() | st.booleans() | st.integers() | st.text(max_size=10)
json_value = st.recursive(
    json_scalar,
    lambda children: st.lists(children, max_size=3) | st.dictionaries(st.text(max_size=5), children, max_size=3),
    max_leaves=8,
)


@given(json_value)
def test_malformed_stored_values_survive_repeated_normalization(value):
    policy = {'trigger': {'group-respond-rules': {'enabled': value}}, 'extension': {'original': value}}
    normalized = schema.coerce_policy(copy.deepcopy(policy))
    again = schema.coerce_policy(copy.deepcopy(normalized))
    assert again == normalized
    assert normalized['extension'] == policy['extension']
    expected = value.lower() == 'true' if isinstance(value, str) and value.lower() in ('true', 'false') else value
    assert normalized['trigger']['group-respond-rules']['enabled'] == expected
    writable = {'trigger': normalized['trigger']}
    if isinstance(expected, bool):
        assert schema.validate_policy(writable) == writable
    else:
        with pytest.raises(ValueError, match='enabled'):
            schema.validate_policy(writable)


@pytest.mark.parametrize('number', ['NaN', 'inf', '-Infinity', '1e999'])
def test_validate_delay_requires_finite_duration(number):
    with pytest.raises(ValueError, match='finite'):
        schema.validate_policy({'output': {'force-delay': {'max': number}}})


@pytest.mark.asyncio
@given(st.lists(st.text(alphabet='ab!?雪 ', min_size=1, max_size=4), min_size=2, max_size=6), st.booleans())
async def test_fragmentation_does_not_change_prefix_removal(parts, quoted):
    prefix = ''.join(parts)
    tail = 'query ' + prefix
    chain = [Plain(text=part) for part in parts] + [Plain(text=tail)]
    if quoted:
        chain.insert(0, Quote(id=1, origin=MessageChain([Plain(text=prefix)])))
    incoming = MessageChain(chain)
    result = await PrefixRule(None).match(str(incoming), incoming, {'prefix': [prefix]}, None)
    assert result.matching and str(result.replacement) == tail
    if quoted:
        assert str(result.replacement[0].origin) == prefix
