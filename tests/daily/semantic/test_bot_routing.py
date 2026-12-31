"""Check the decisions bot owners see while editing routes and message policies."""

from collections import Counter
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hypothesis import example, given, strategies as st
import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.message_policy.manager import MessagePolicyManager
from langbot.pkg.pipeline.ratelimit.algos import fixedwin
from tests.daily.semantic import semantic_examples
from tests.factories import FakeApp, text_query
from tests.unit_tests.api.service.test_bot_message_policy import WORKSPACE, make_service, route
from tests.unit_tests.platform.test_bot_command_routing import make_bot

pytestmark = pytest.mark.daily_semantic

CONTEXT = ExecutionContext(instance_uuid='local', workspace_uuid=WORKSPACE, placement_generation=1)
RULES = {
    'signup': ('message_text', 'starts_with', '/join'),
    'group': ('chat_type', 'eq', 'group'),
    'mention': ('is_at_bot', 'eq', True),
    'plain': ('is_at_bot', 'eq', False),
    'returns': ('message_text', 'contains', '退款'),
}
binding = st.tuples(
    st.integers(-2, 2),
    st.booleans(),
    st.sampled_from(['pipeline', 'discard']),
    st.lists(st.sampled_from(list(RULES)), unique=True, max_size=3),
)


@pytest.mark.contract('semantic_bot_routing')
@semantic_examples
@given(
    rules=st.lists(binding, min_size=1, max_size=7),
    text=st.sampled_from(['/join 王', '申请退款', '/join 退款', 'hi', '退款', '']),
    group=st.booleans(),
    mentioned=st.booleans(),
    split=st.integers(0, 8),
)
@example(
    rules=[
        (2, False, 'discard', []),
        (1, True, 'pipeline', ['mention', 'signup']),
        (1, True, 'discard', ['group']),
        (-1, True, 'discard', []),
    ],
    text='/join 王',
    group=True,
    mentioned=True,
    split=2,
)
@example(
    rules=[(1, True, 'discard', ['returns']), (2, True, 'pipeline', ['plain'])],
    text='退款',
    group=False,
    mentioned=False,
    split=1,
)
@example(rules=[(1, True, 'discard', ['group'])], text='hi', group=False, mentioned=False, split=0)
async def test_draft_order_saved_order_and_live_delivery_choose_the_same_rule(rules, text, group, mentioned, split):
    service = make_service()
    bot = make_bot()
    bot.adapter = SimpleNamespace(bot_account_id='ours')
    facts = {
        'signup': text.startswith('/join'),
        'group': group,
        'mention': mentioned,
        'plain': not mentioned,
        'returns': '退款' in text,
    }
    chain = [
        {'type': 'Plain', 'text': text[:split]},
        {'type': 'At', 'target': 'ours' if mentioned else 'someone'},
        {'type': 'Plain', 'text': text[split:]},
    ]
    sample = {'message_chain': chain, 'chat_type': 'group' if group else 'person'}
    drafts = []
    matches = set()
    for index, (priority, enabled, target, names) in enumerate(rules):
        filters = [dict(zip(('field', 'operator', 'value'), RULES[key], strict=True)) for key in names]
        drafts.append(route(f'r{index}', target, priority=priority, enabled=enabled, filters=filters, order=index))
        if enabled and all(facts[key] for key in names):
            matches.add(f'r{index}')

    # Reordering the editor rows changes the winner of a tie even if old order fields remain.
    for rows in (drafts, drafts[::-1]):
        winner = max((row for row in rows if row['id'] in matches), key=lambda row: row['priority'], default=None)
        saved = await service._normalize_event_bindings(CONTEXT, rows)
        bot.bot_entity.event_bindings = json.dumps(saved)
        service.get_bot = AsyncMock(return_value={'event_bindings': bot.bot_entity.event_bindings})
        for bindings in (rows, None):
            result = await service.dry_run_event_route(
                CONTEXT,
                'bot-123',
                'message.received',
                sample,
                context={'bot_account_id': 'ours'},
                event_bindings=bindings,
            )
            assert result['matched'] is (winner is not None)
            assert result['binding_id'] == (winner['id'] if winner else None)
            if winner:
                assert result['matched_binding_index'] == rows.index(winner)
                assert result['target_type'] == winner['target_type']
            else:
                assert result['failure_code'] == 'route_not_found'
        actual = bot._resolve_eba_event_binding(dict(sample), 'message.received')
        assert (actual['id'] if actual else None) == (winner['id'] if winner else None)


@pytest.mark.contract('semantic_message_windows')
@semantic_examples
@given(
    limit=st.integers(1, 4),
    window=st.integers(2, 25),
    actions=st.lists(
        st.tuples(
            st.sampled_from(('alice', 'bob')), st.sampled_from(('sales', 'support')), st.booleans(), st.integers(0, 3)
        ),
        max_size=10,
    ),
)
@example(
    limit=1,
    window=3,
    actions=[
        ('alice', 'sales', True, 0),
        ('alice', 'sales', False, 0),
        ('bob', 'sales', False, 0),
        ('alice', 'support', False, 0),
        ('alice', 'sales', False, 0),
    ],
)
async def test_message_previews_do_not_charge_the_window_and_policy_reloads_keep_counts(limit, window, actions):
    manager = MessagePolicyManager(FakeApp())
    now = 100 * window
    clock = SimpleNamespace(time=lambda: now, monotonic=lambda: now)
    counts = Counter()
    policy = {
        'safety': {'rate-limit': {'enabled': True, 'strategy': 'drop', 'limitation': limit, 'window-length': window}}
    }
    # Fill one quota even for short input traces, then cross a window boundary.
    charge = ('alice', 'sales', False, 0)
    trace = [charge] * limit + actions + [charge, ('alice', 'sales', False, window)]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fixedwin, 'time', clock)
        for user, bot, preview_only, advance in trace:
            now += advance
            key = (now // window, bot, user)
            expected = 'safety.rate-limit' if counts[key] >= limit else None
            runtime = await manager.compile(policy, bot_uuid=bot)

            async def check(preview):
                query = text_query('hello', sender_id=user, bot_uuid=bot, pipeline_uuid=None)
                object.__setattr__(query, '_execution_context', CONTEXT)
                runtime.attach(query)
                async with runtime.admit(query, preview=preview) as reason:
                    assert reason == expected

            await check(True)
            await check(True)
            if not preview_only:
                await check(False)
                if expected is None:
                    counts[key] += 1
