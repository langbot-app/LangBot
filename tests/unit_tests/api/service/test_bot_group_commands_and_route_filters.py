"""BotService side of LANG-881: the group command switch and route filter fields."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.message_policy import schema
from langbot.pkg.message_policy.manager import MessagePolicyManager
from tests.factories import FakeApp
from tests.unit_tests.api.service.test_bot_message_policy import WORKSPACE, make_service, route, stored_values
from tests.unit_tests.platform.test_group_command_bypass import WORKFLOW, group_command, policy_app
from tests.unit_tests.platform.test_bot_command_routing import FakeCommandManifest, make_bot

CONTEXT = ExecutionContext(instance_uuid='inst-1', workspace_uuid=WORKSPACE, placement_generation=1)
TEXT_ROUTE = {'field': 'text', 'operator': 'starts_with', 'value': '/signup'}
MESSAGE_TEXT_ROUTE = {'field': 'message_text', 'operator': 'starts_with', 'value': '/signup'}


# ------------------------------------------------------------------ defaults


async def test_new_bots_answer_group_commands_without_mention_unless_told_otherwise():
    service = make_service(stored_bot={'enable': False})
    base = {'name': 'Bot', 'adapter': 'onebot-v11', 'adapter_config': {}, 'event_bindings': [route('r1', 'discard')]}

    await service.create_bot(WORKSPACE, dict(base))
    assert stored_values(service)['command_settings']['group_bypass_respond_rules'] is True

    await service.create_bot(
        WORKSPACE, {**base, 'command_settings': {'prefixes': ['/'], 'group_bypass_respond_rules': False}}
    )
    assert stored_values(service)['command_settings']['group_bypass_respond_rules'] is False


@pytest.mark.parametrize(('stored', 'expected'), [({}, None), ({'group_bypass_respond_rules': True}, True)])
async def test_an_update_without_the_key_keeps_the_stored_value(stored, expected):
    service = make_service(stored_bot={'uuid': 'bot', 'command_settings': {'prefixes': ['/'], **stored}})

    await service.update_bot(WORKSPACE, 'bot', {'command_settings': {'prefixes': ['!']}})

    saved = stored_values(service)['command_settings']
    assert saved['prefixes'] == ['!']
    # An old bot with no key stays without it, which means off.
    assert saved.get('group_bypass_respond_rules') is expected


async def test_the_switch_must_be_a_boolean():
    service = BotService(SimpleNamespace())
    with pytest.raises(ValueError, match='group_bypass_respond_rules must be a boolean'):
        await service._normalize_command_settings(WORKSPACE, {'group_bypass_respond_rules': 'yes'})
    normalized = await service._normalize_command_settings(WORKSPACE, {'group_bypass_respond_rules': True})
    assert normalized['group_bypass_respond_rules'] is True


# ------------------------------------------------------------ save validation


async def test_saving_a_route_rejects_an_unknown_filter_field():
    service = make_service()

    with pytest.raises(ValueError, match=r'text.*message_text'):
        await service._normalize_event_bindings(WORKSPACE, [route('r1', filters=[TEXT_ROUTE])])

    saved = await service._normalize_event_bindings(
        WORKSPACE,
        [
            route('r1', filters=[MESSAGE_TEXT_ROUTE]),
            route('r2', filters=[{'field': 'sender.id', 'operator': 'eq', 'value': 'u1'}]),
            route('r3', event_pattern='*', target_type='discard', filters=[{'field': 'member', 'operator': 'eq'}]),
        ],
    )
    assert [item['filters'] for item in saved][:2] == [
        [MESSAGE_TEXT_ROUTE],
        [{'field': 'sender.id', 'operator': 'eq', 'value': 'u1'}],
    ]


async def test_a_stored_legacy_route_stays_writable_while_its_filters_are_unchanged():
    service = make_service()
    stored = [route('r1', filters=[TEXT_ROUTE])]

    saved = await service._normalize_event_bindings(
        WORKSPACE, [route('r1', filters=[TEXT_ROUTE], enabled=False)], current_bindings=stored
    )
    assert saved[0]['filters'] == [TEXT_ROUTE] and saved[0]['enabled'] is False

    changed = {**TEXT_ROUTE, 'value': '/join'}
    with pytest.raises(ValueError, match='Unknown route filter field'):
        await service._normalize_event_bindings(WORKSPACE, [route('r1', filters=[changed])], current_bindings=stored)
    with pytest.raises(ValueError, match='Unknown route filter field'):
        await service._normalize_event_bindings(WORKSPACE, [route('r2', filters=[TEXT_ROUTE])], current_bindings=stored)


# ------------------------------------------------------------------ preview


def preview_service(bot, live_bot):
    app = FakeApp()
    app.sensitive_meta = policy_app().sensitive_meta
    app.message_policy_mgr = MessagePolicyManager(app)
    app.platform_mgr = SimpleNamespace(find_runtime_bot=Mock(return_value=live_bot))
    app.plugin_connector = SimpleNamespace(require_workspace_context=AsyncMock())
    app.workflow_service = SimpleNamespace(get_workflow=AsyncMock(return_value={**WORKFLOW, 'is_enabled': True}))
    service = BotService(app)
    service.get_bot = AsyncMock(return_value=bot)
    return service


def default_routes():
    return [
        route('private', filters=[{'field': 'chat_type', 'operator': 'eq', 'value': 'person'}]),
        route(
            'group',
            filters=[
                {'field': 'chat_type', 'operator': 'eq', 'value': 'group'},
                {'field': 'is_at_bot', 'operator': 'eq', 'value': True},
            ],
        ),
    ]


GROUP_SAMPLE = {'chat_type': 'group', 'chat_id': 'g1', 'sender': {'id': 'u1'}}


@pytest.mark.parametrize('text', ['/help', '/draw cat', '/signup Mia'])
@pytest.mark.parametrize('bypass', [True, False])
async def test_preview_and_runtime_agree_for_an_unmentioned_group_command(text, bypass):
    settings = {
        'enabled': True,
        'prefixes': ['/'],
        'processors': [{'plugin_id': 'author/example'}],
        'group_bypass_respond_rules': bypass,
    }
    live_bot = make_bot(settings)
    live_bot.ap.plugin_connector.list_commands.return_value = [FakeCommandManifest('author/example', 'draw')]
    live_bot.ap.workflow_service = SimpleNamespace(command_workflows=AsyncMock(return_value=[WORKFLOW]))
    bot = {'event_bindings': default_routes(), 'message_policy': schema.default_policy(), 'command_settings': settings}
    service = preview_service(bot, live_bot)

    preview = await service.dry_run_event_route(
        CONTEXT, 'bot-123', 'message.received', {**GROUP_SAMPLE, 'message_text': text}
    )
    _, _, executed, _ = await group_command(text, bypass)

    assert preview['matched'] is bool(executed)
    if bypass:
        assert preview['group_rules'] == 'bypassed_by_command'
        assert any(step.get('group_rules') == 'bypassed_by_command' for step in preview['diagnostic_details'])
    else:
        assert preview['failure_code'] == 'message_policy'
        assert preview['reason'].endswith('trigger.group-respond-rules')


async def test_preview_keeps_an_unregistered_group_command_behind_the_group_rules():
    settings = {'enabled': True, 'prefixes': ['/'], 'processors': [], 'group_bypass_respond_rules': True}
    bot = {'event_bindings': default_routes(), 'message_policy': schema.default_policy(), 'command_settings': settings}
    service = preview_service(bot, make_bot(settings))

    preview = await service.dry_run_event_route(
        CONTEXT, 'bot-123', 'message.received', {**GROUP_SAMPLE, 'message_text': '/unknown'}
    )
    assert preview['matched'] is False
    assert 'group_rules' not in preview


async def test_preview_reports_an_unknown_filter_field_instead_of_matching():
    bot = {'event_bindings': [route('r1', 'discard', filters=[TEXT_ROUTE])]}
    service = preview_service(bot, None)

    # A sample naming the wrong field used to make the route look like it matched.
    preview = await service.dry_run_event_route(
        CONTEXT, 'bot-123', 'message.received', {'chat_type': 'group', 'text': '/signup Mia'}
    )
    assert preview['matched'] is False
    assert preview['failure_code'] == 'unknown_filter_field'
    assert 'text' in preview['reason'] and 'message_text' in preview['reason']
    assert preview['diagnostic_details'][0]['unknown_fields'] == ['text']


async def test_preview_builds_the_message_from_message_text():
    bot = {'event_bindings': [route('r1', 'discard', filters=[MESSAGE_TEXT_ROUTE])]}
    service = preview_service(bot, None)

    preview = await service.dry_run_event_route(
        CONTEXT, 'bot-123', 'message.received', {'chat_type': 'group', 'message_text': '/signup Mia'}
    )
    assert preview['matched'] is True and preview['binding_id'] == 'r1'

    at_route = {'field': 'is_at_bot', 'operator': 'eq', 'value': True}
    bot['event_bindings'] = [route('r2', 'discard', filters=[at_route])]
    preview = await service.dry_run_event_route(
        CONTEXT,
        'bot-123',
        'message.received',
        {'chat_type': 'group', 'message_text': 'hi', 'is_at_bot': True},
        context={'bot_account_id': 'acct'},
    )
    assert preview['matched'] is True


async def test_preview_finds_a_command_behind_a_mention():
    settings = {'enabled': True, 'prefixes': ['/'], 'processors': [], 'group_bypass_respond_rules': False}
    bot = {'event_bindings': default_routes(), 'message_policy': schema.default_policy(), 'command_settings': settings}
    service = preview_service(bot, make_bot(settings))

    preview = await service.dry_run_event_route(
        CONTEXT,
        'bot-123',
        'message.received',
        {**GROUP_SAMPLE, 'message_text': '/help', 'is_at_bot': True},
        context={'bot_account_id': 'acct'},
    )
    # Mentioned, so the group rules pass with the switch off; the command answers, not the Chat.
    assert preview['matched'] is True
    assert preview['target']['target_type'] == 'plugin_command'
    assert preview['target']['target_name'] == '/help'


@pytest.mark.parametrize('selected', ['default', 'other'])
async def test_group_bypass_preview_respects_selected_runner(selected):
    from tests.unit_tests.platform.test_bot_command_routing import bind_runner, runner_command

    settings = {'group_bypass_respond_rules': True, 'processors': [{'plugin_id': 'author/demo'}]}
    live = make_bot(settings)
    bind_runner(live, f'plugin:author/demo/{selected}')
    live.ap.plugin_connector.list_commands.return_value = [runner_command()]
    bot = {'event_bindings': [route('group')], 'message_policy': schema.default_policy(), 'command_settings': settings}
    preview = await preview_service(bot, live).dry_run_event_route(
        CONTEXT, 'bot-123', 'message.received', {**GROUP_SAMPLE, 'message_text': '/sessions'}
    )
    assert preview['matched'] == (selected == 'default')
    if selected == 'default':
        assert preview['group_rules'] == 'bypassed_by_command'
    else:
        assert preview['failure_code'] == 'message_policy'


@pytest.mark.parametrize('kind', ['pipeline', 'agent'])
@pytest.mark.parametrize('denied', [False, True])
async def test_preview_help_and_execution_choose_the_same_session_owner(monkeypatch, kind, denied):
    """Even if an old runtime advertises a collision, /sessions must save the page used by /resume."""
    from langbot_plugin.api.definition.abstract.platform.adapter import AbstractMessagePlatformAdapter
    from langbot.pkg.agent.runner import session_controls
    from tests.unit_tests.platform.test_bot_command_routing import make_message_event, runner_command, session_bot

    live, policy = session_bot(kind)
    ap = live.ap
    owner = 'author/example'
    descriptor = ap.runner_registry.get.return_value
    declarations = descriptor.raw_manifest['metadata']['session_controls']['commands']
    declarations['sessions'] = {'en_US': 'Runner list'}
    # A stale or mixed-version runtime. New SDKs reject this same-owner duplicate on registration.
    ap.plugin_connector.list_commands.return_value = [
        runner_command(owner),
        runner_command(owner, name='ping'),
        runner_command('author/wrong'),
        FakeCommandManifest('author/fallback', 'sessions'),
    ]
    ap.plugin_connector.execute_command = Mock(side_effect=AssertionError('wrong command owner'))
    settings = live.bot_entity.command_settings
    if denied:
        settings['plugin_permissions'] = {f'{owner}/sessions': 'admins'}
    bot = {
        'event_bindings': [route('route', kind, target_uuid='target')],
        'message_policy': schema.default_policy(),
        'command_settings': settings,
    }
    service = preview_service(bot, live)
    invoke = AsyncMock(return_value=SimpleNamespace(text='1. A 2. B', settings={}))
    monkeypatch.setattr(session_controls, 'session_operation', invoke)
    lookup = ap.pipeline_mgr.get_pipeline_by_uuid if kind == 'pipeline' else ap.agent_service.get_agent
    sample = {'chat_type': 'private', 'sender': {'id': '1001'}, 'chat_id': '1001', 'message_text': '/sessions'}
    preview = await service.dry_run_event_route(CONTEXT, 'bot-123', 'message.received', sample)
    assert preview['matched'] is not denied
    assert preview['target_uuid'] == 'author/example/sessions'
    assert preview['failure_code'] == ('command_permission_denied' if denied else None)
    invoke.assert_not_awaited()
    lookup.assert_awaited_once()
    ap.runner_registry.list_runners.assert_awaited_once()
    ap.runner_registry.get.assert_not_awaited()

    async def send(text):
        lookup.reset_mock()
        ap.runner_registry.list_runners.reset_mock()
        policy.send_command_reply.reset_mock()
        event = make_message_event(text)
        adapter = Mock(spec=AbstractMessagePlatformAdapter)
        query, _ = await live._begin_message(event, adapter)
        try:
            assert await live._try_handle_plugin_command(event, adapter)
            lookup.assert_awaited_once()
            ap.runner_registry.list_runners.assert_awaited_once()
            ap.runner_registry.get.assert_not_awaited()
            if policy.send_command_reply.await_count:
                return str(policy.send_command_reply.await_args.args[1])
            return ''
        finally:
            await ap.query_pool.remove_query(query)

    help_text = await send('/help')
    assert '/ping' in help_text
    assert help_text.count('/sessions —') == int(not denied)
    assert ('Runner list' in help_text) is not denied
    assert [call.args[-2] for call in invoke.await_args_list] == ['describe']
    invoke.reset_mock()
    reply = await send('/sessions')
    if denied:
        assert not reply
        invoke.assert_not_awaited()
        assert live._record_event_route_trace.await_args.kwargs['failure_code'] == 'command_permission_denied'
    else:
        assert '2. B' in reply
        await send('/resume 2')
        assert [call.args[-2:] for call in invoke.await_args_list] == [('sessions', ''), ('resume', '2')]
    ap.plugin_connector.execute_command.assert_not_called()
    assert any('Duplicate /sessions' in call.args[0] for call in live.logger.warning.await_args_list)


@pytest.mark.parametrize('kind', ['pipeline', 'agent'])
async def test_scoped_command_denial_does_not_match_another_runner_or_global_fallback(kind):
    from langbot.pkg.command.builtin import _help
    from tests.unit_tests.platform.test_bot_command_routing import bind_runner, make_message_event, runner_command

    settings = {'plugin_permissions': {'author/second/sessions': 'admins'}}
    live = make_bot(settings)
    bind_runner(live, 'plugin:author/second/default')
    live.ap.plugin_connector.list_commands.return_value = [
        runner_command('author/first'),
        runner_command('author/second'),
        FakeCommandManifest('author/global', 'sessions'),
    ]
    binding = route('route', kind, target_uuid='target')
    bot = {'event_bindings': [binding], 'message_policy': schema.default_policy(), 'command_settings': settings}
    preview = await preview_service(bot, live).dry_run_event_route(
        CONTEXT, 'bot-123', 'message.received', {**GROUP_SAMPLE, 'message_text': '/sessions'}
    )
    assert not preview['matched'] and preview['failure_code'] == 'command_permission_denied'
    assert preview['target_uuid'] == 'author/second/sessions'
    event = make_message_event('/sessions', chat_type='group')
    object.__setattr__(event, '_entry_query', SimpleNamespace(_listener_plugins=None))
    object.__setattr__(event, '_selected_route', binding)
    assert '/sessions' not in await _help(live, event, settings, False)
    assert '/sessions — List for author/second' in await _help(live, event, settings, True)
    live._execute_matched_plugin_command = AsyncMock()
    assert await live._try_handle_plugin_command(event, Mock())
    live._execute_matched_plugin_command.assert_not_awaited()
    assert live._record_event_route_trace.await_args.kwargs['failure_code'] == 'command_permission_denied'
