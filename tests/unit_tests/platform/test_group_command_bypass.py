"""Group commands without @: ``command_settings.group_bypass_respond_rules`` at runtime (LANG-881)."""

from __future__ import annotations

from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.command.permissions import commands_bypass_group_rules
from langbot.pkg.message_policy import schema
from langbot.pkg.message_policy.manager import MessagePolicyManager
from langbot.pkg.platform import botmgr
from langbot.pkg.platform.botmgr import RuntimeBot
from tests.factories import FakeApp, group_text_query
from tests.unit_tests.platform.test_bot_command_routing import FakeCommandManifest, make_bot, make_message_event

CONTEXT = ExecutionContext(instance_uuid='inst-1', workspace_uuid='ws-1', placement_generation=1)
WORKFLOW = {
    'uuid': 'wf-1',
    'triggers': [{'type': 'command', 'name': 'signup', 'aliases': ['join'], 'args': [], 'bots': 'all'}],
}


def policy_app():
    app = FakeApp()
    app.sensitive_meta = SimpleNamespace(data={'words': [], 'mask': '*', 'mask_word': ''})
    return app


def settings(bypass):
    value = {'enabled': True, 'prefixes': ['/'], 'processors': [{'plugin_id': 'author/example'}]}
    if bypass is not None:
        value['group_bypass_respond_rules'] = bypass
    return value


async def group_command(text, bypass, policy=None):
    """A bot with a real compiled message policy and an un-mentioned group message ``text``."""
    bot = make_bot(settings(bypass))
    bot.ap.plugin_connector.list_commands.return_value = [FakeCommandManifest('author/example', 'draw')]
    bot.ap.workflow_service = SimpleNamespace(command_workflows=AsyncMock(return_value=[WORKFLOW]))
    executed = []

    async def execute(**kwargs):
        executed.append(('command', kwargs['command_name'], botmgr._GROUP_RULES_BYPASSED_BY_COMMAND.get()))
        return True

    async def dispatch(event, adapter, binding, **kwargs):
        executed.append(('workflow', binding['target_uuid'], botmgr._GROUP_RULES_BYPASSED_BY_COMMAND.get()))
        return {'status': 'delivered'}

    bot._execute_matched_plugin_command = execute
    bot._dispatch_eba_workflow = dispatch
    runtime = await MessagePolicyManager(policy_app()).compile(policy or schema.default_policy(), bot_uuid='bot-123')
    query = group_text_query(text, sender_id='u1', group_id='g1', bot_uuid='bot-123', pipeline_uuid=None)
    object.__setattr__(query, '_execution_context', CONTEXT)
    runtime.attach(query)
    event = make_message_event(text, chat_type='group', chat_id='g1')
    object.__setattr__(event, '_entry_query', query)
    result = await bot._try_handle_plugin_command(event, SimpleNamespace(reply_message=AsyncMock()))
    return bot, result, executed, query


def dropped_item(bot):
    """The policy item of the recorded drop trace, if any."""
    for call in bot._record_event_route_trace.await_args_list:
        details = call.kwargs.get('details') or {}
        if call.kwargs.get('status') == 'discarded' and 'policy_item' in details:
            return details['policy_item']
    return None


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('/help', ('command', 'help')),
        ('/draw cat', ('command', 'draw')),
        ('/signup Mia', ('workflow', 'wf-1')),
        ('/join Mia', ('workflow', 'wf-1')),
    ],
)
@pytest.mark.parametrize('bypass', [True, False, None])
async def test_registered_group_command_without_mention_follows_the_switch(text, expected, bypass):
    bot, _, executed, _ = await group_command(text, bypass)

    if bypass:
        assert executed == [(*expected, True)]
        assert dropped_item(bot) is None
    else:
        # Off, and a bot saved before the setting existed, keep requiring @ or the wake-up prefix.
        assert executed == []
        assert dropped_item(bot) == 'group-respond-rules'


async def test_unregistered_command_still_meets_the_group_rules():
    bot, result, executed, query = await group_command('/unknown', True)

    assert result is False and executed == []
    # Not a command, so it is admitted as a normal message, where the group rules apply.
    async with query._message_policy.admit(query) as item:
        assert item == 'trigger.group-respond-rules'


async def test_access_control_still_blocks_a_bypassed_command():
    policy = schema.merge_policy(
        schema.default_policy(),
        {'trigger': {'access-control': {'mode': 'blacklist', 'blacklist': ['group_g1'], 'whitelist': []}}},
    )
    bot, _, executed, _ = await group_command('/help', True, policy)

    assert executed == []
    assert dropped_item(bot) == 'access-control'


async def test_private_chat_is_unaffected_and_not_marked():
    bot = make_bot(settings(True))
    runtime = await MessagePolicyManager(policy_app()).compile(schema.default_policy(), bot_uuid='bot-123')
    from tests.factories import text_query

    query = text_query('/help', sender_id='u1', bot_uuid='bot-123', pipeline_uuid=None)
    object.__setattr__(query, '_execution_context', CONTEXT)
    runtime.attach(query)
    async with bot._admit_command(query, 'help') as item:
        assert item is None
        assert botmgr._GROUP_RULES_BYPASSED_BY_COMMAND.get() is False
    assert botmgr._GROUP_RULES_BYPASSED_BY_COMMAND.get() is False


async def test_route_traces_recorded_during_a_bypassed_command_say_why():
    bot = make_bot(settings(True))
    bot.ap.instance_config = SimpleNamespace(data={})
    bot._record_event_route_trace = RuntimeBot._record_event_route_trace.__get__(bot)
    token = botmgr._GROUP_RULES_BYPASSED_BY_COMMAND.set(True)
    try:
        marked = await bot._record_event_route_trace(event_type='message.received', status='skipped', text='x')
    finally:
        botmgr._GROUP_RULES_BYPASSED_BY_COMMAND.reset(token)
    plain = await bot._record_event_route_trace(event_type='message.received', status='skipped', text='x')

    assert marked['group_rules'] == 'bypassed_by_command'
    assert 'group_rules' not in plain


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        (None, False),
        ({}, False),
        ({'group_bypass_respond_rules': False}, False),
        ({'group_bypass_respond_rules': True}, True),
        ({'group_bypass_respond_rules': True, 'enabled': False}, False),
        ({'group_bypass_respond_rules': 'true'}, False),
    ],
)
def test_switch_reads_only_a_real_true(value, expected):
    assert commands_bypass_group_rules(value) is expected


async def test_message_text_filter_matches_a_real_message_event():
    event = make_message_event('/signup Mia', chat_type='group', chat_id='g1')
    selected, steps = RuntimeBot._evaluate_eba_event_bindings(
        [
            {
                'id': 'r1',
                'event_pattern': 'message.received',
                'target_type': 'workflow',
                'target_uuid': 'wf-1',
                'filters': [{'field': 'message_text', 'operator': 'starts_with', 'value': '/signup'}],
            }
        ],
        event,
        'message.received',
    )
    assert selected['id'] == 'r1', steps
