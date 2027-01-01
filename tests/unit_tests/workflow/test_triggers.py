from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.command import builtin
from langbot.pkg.api.application import capabilities
from langbot.pkg.workflow import operations
from langbot.pkg.workflow.scheduler import WorkflowScheduler
from langbot.pkg.workflow.triggers import (
    cron_matches,
    parse_command_args,
    schedule_due,
    validate_triggers,
)


def at(text):
    return datetime.fromisoformat(text)


def test_cron_fields_lists_ranges_and_steps():
    assert cron_matches('0 8 * * *', at('2026-11-28T08:00'))
    assert not cron_matches('0 8 * * *', at('2026-11-28T08:01'))
    assert cron_matches('*/15 9-17 * * 1-5', at('2026-11-30T09:45'))  # Monday
    assert not cron_matches('*/15 9-17 * * 1-5', at('2026-11-29T09:45'))  # Sunday
    assert cron_matches('30 7 * * 0', at('2026-11-29T07:30'))
    assert cron_matches('30 7 * * 7', at('2026-11-29T07:30'))
    # Both day fields restricted: either one matches, as in standard cron.
    assert cron_matches('0 0 1 * 1', at('2026-12-01T00:00'))
    assert cron_matches('0 0 1 * 1', at('2026-11-30T00:00'))


def test_cron_step_from_a_start_value_runs_to_the_end_of_the_field():
    """5/15 means minutes 5, 20, 35 and 50, as in standard cron and the schedule parser."""
    from langbot.pkg.schedule.parser import CronExpression
    from langbot.pkg.workflow.triggers import parse_cron

    assert parse_cron('5/15 * * * *')[0] == {5, 20, 35, 50}
    assert parse_cron('5/15 * * * *')[0] == set(CronExpression.parse('5/15 * * * *').minute)
    assert cron_matches('5/15 * * * *', at('2026-01-01T00:20'))
    assert cron_matches('0 22/1 * * *', at('2026-01-01T23:00'))
    assert not cron_matches('0 22/1 * * *', at('2026-01-01T21:00'))
    # A value without a step still means that value alone.
    assert parse_cron('5 * * * *')[0] == {5}


def test_every_minutes_counts_from_midnight():
    assert schedule_due({'every': 30}, at('2026-11-28T10:30'))
    assert not schedule_due({'every': 30}, at('2026-11-28T10:31'))


@pytest.mark.parametrize('expression', ['0 8 * *', '61 * * * *', '* * * * 8', 'x * * * *'])
def test_invalid_cron_is_rejected(expression):
    with pytest.raises(ValueError):
        validate_triggers(
            [{'type': 'schedule', 'cron': expression, 'bot_uuid': 'b', 'targets': [{'type': 'group', 'id': '1'}]}]
        )


def test_command_arguments_last_takes_the_rest():
    trigger = {'args': [{'name': 'city', 'required': True}, {'name': 'note'}]}
    assert parse_command_args(trigger, '北京 明天 会下雨吗') == ({'city': '北京', 'note': '明天 会下雨吗'}, [])
    assert parse_command_args(trigger, '') == ({'city': '', 'note': ''}, ['city'])
    assert parse_command_args({'args': []}, 'ignored') == ({}, [])


def test_validation_of_each_trigger_kind():
    triggers = [
        {'type': 'message'},
        {'type': 'command', 'name': '天气', 'aliases': ['tq'], 'args': [{'name': 'city'}], 'bots': 'all'},
        {'type': 'schedule', 'every': 60, 'bot_uuid': 'b', 'targets': [{'type': 'group', 'id': '42'}]},
        {'type': 'webhook', 'bot_uuid': 'b'},
        {'type': 'event', 'events': ['group.member_joined']},
    ]
    validate_triggers(triggers)
    assert len(triggers[3]['secret']) >= 16
    kept = triggers[3]['secret']
    validate_triggers(triggers)
    assert triggers[3]['secret'] == kept
    for bad in (
        [{'type': 'command', 'name': 'has space'}],
        [{'type': 'command', 'name': 'a', 'aliases': ['a']}],
        [{'type': 'schedule', 'every': 0, 'bot_uuid': 'b', 'targets': [{'type': 'group', 'id': '1'}]}],
        [{'type': 'schedule', 'every': 5, 'bot_uuid': 'b', 'targets': []}],
        [{'type': 'webhook'}],
        [{'type': 'unknown'}],
    ):
        with pytest.raises(ValueError):
            validate_triggers(bad)


def bot(workspace, uuid):
    instance = SimpleNamespace(
        enable=True,
        workspace_uuid=workspace,
        bot_entity=SimpleNamespace(uuid=uuid),
        execution_context=SimpleNamespace(workspace_uuid=workspace, bot_uuid=uuid),
        run_triggered_workflow=AsyncMock(return_value=('e', None)),
    )

    async def delivery(handler, *args, **kwargs):
        return await handler(*args, **kwargs)

    instance._run_event_delivery = delivery
    return instance


async def test_scheduler_fires_each_slot_once_per_target_in_workflow_timezone():
    sender = bot('w', 'bot-a')
    workflow = {
        'uuid': 'wf',
        'timezone': 'Asia/Shanghai',
        'triggers': [
            {
                'type': 'schedule',
                'cron': '0 8 * * *',
                'bot_uuid': 'bot-a',
                'targets': [{'type': 'group', 'id': '1'}, {'type': 'group', 'id': '2'}],
            },
            {'type': 'schedule', 'every': 1, 'bot_uuid': 'not-running', 'targets': [{'type': 'group', 'id': '3'}]},
        ],
    }
    ap = SimpleNamespace(
        platform_mgr=SimpleNamespace(bots=[sender]),
        workflow_service=SimpleNamespace(workflows_with_trigger=AsyncMock(return_value=[workflow])),
        logger=SimpleNamespace(warning=lambda *_: None),
    )
    scheduler = WorkflowScheduler(ap)
    # 08:00 in Shanghai is 00:00 UTC.
    moment = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)
    for task in await scheduler.tick(moment):
        await task
    assert sender.run_triggered_workflow.await_count == 2
    assert await scheduler.tick(moment) == []
    assert await scheduler.tick(datetime(2026, 11, 28, 0, 1, tzinfo=timezone.utc)) == []


async def test_help_lists_workflow_commands_the_sender_may_run():
    workflow = {
        'name': '天气',
        'triggers': [
            {'type': 'command', 'name': '天气', 'args': [{'name': 'city'}], 'bots': 'all'},
            {'type': 'command', 'name': 'ban', 'admin_only': True, 'bots': 'all'},
            {'type': 'command', 'name': 'other', 'bots': ['someone-else']},
        ],
    }
    runtime_bot = SimpleNamespace(
        ap=SimpleNamespace(workflow_service=SimpleNamespace(command_workflows=AsyncMock(return_value=[workflow]))),
        execution_context=None,
        bot_entity=SimpleNamespace(uuid='me'),
        _effective_plugin_commands=AsyncMock(return_value=[]),
    )
    text = await builtin._help(
        runtime_bot,
        None,
        {'prefixes': ['/'], 'builtin': {name: {'enabled': False} for name in builtin.DESCRIPTIONS}},
        False,
    )
    assert '/天气 <city> — 天气' in text
    assert '/ban' not in text and '/other' not in text


async def platform(config, ap, runtime):
    return await operations.platform(config, ap, runtime, capabilities.call_platform_api)


async def test_platform_step_rejects_unsupported_actions_and_calls_supported_ones():
    adapter = SimpleNamespace(
        get_supported_apis=lambda: ['mute_member', 'call_platform_api'],
        mute_member=AsyncMock(return_value=None),
        call_platform_api=AsyncMock(return_value={'ok': True}),
    )
    running = SimpleNamespace(adapter=adapter)
    ap = SimpleNamespace(platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=running)))
    runtime = SimpleNamespace(execution_context=SimpleNamespace(bot_uuid='b'))
    await platform(
        {'action': 'mute_member', 'params': {'group_id': '1', 'user_id': '2', 'duration': '60'}}, ap, runtime
    )
    adapter.mute_member.assert_awaited_once_with(group_id='1', user_id='2', duration=60)
    result = await platform(
        {'action': 'call_platform_api', 'params': {'action': 'set_group_card', 'params': {'card': 'x'}}}, ap, runtime
    )
    assert result == {'result': {'ok': True}}
    with pytest.raises(ValueError, match='not supported'):
        await platform({'action': 'kick_member', 'params': {'group_id': '1', 'user_id': '2'}}, ap, runtime)


async def test_tts_saves_audio_as_media_and_asr_reads_it_back():
    saved = {}

    async def save_media(data, mime):
        saved['data'] = data
        return 'hash', 'media/abc.mp3', len(data)

    async def get_media(name):
        return saved['data'], 'audio/mpeg'

    tts_model = SimpleNamespace(
        extra_args={'voice': 'alloy'},
        model_entity=SimpleNamespace(extra_args={}),
        execution_context=None,
        provider=SimpleNamespace(invoke_tts=AsyncMock(return_value=(b'ID3audio', 'audio/mpeg'))),
    )
    asr_model = SimpleNamespace(
        execution_context=None, provider=SimpleNamespace(invoke_asr=AsyncMock(return_value=' 你好 '))
    )
    ap = SimpleNamespace(
        model_mgr=SimpleNamespace(
            get_tts_model_by_uuid=AsyncMock(return_value=tts_model),
            get_asr_model_by_uuid=AsyncMock(return_value=asr_model),
        ),
        storage_mgr=SimpleNamespace(media_cache=SimpleNamespace(save_media=save_media, get_media=get_media)),
    )
    runtime = SimpleNamespace(execution_context=None)
    voice = (await operations.tts({'model_uuid': 'm', 'text': '你好'}, ap, runtime))['voice']
    assert voice == '/api/v1/files/media/abc.mp3'
    assert tts_model.provider.invoke_tts.await_args.kwargs['extra_args'] == {'response_format': 'mp3', 'voice': 'alloy'}
    assert await operations.asr({'model_uuid': 'm', 'voice': voice}, ap, runtime) == {'text': '你好'}
    with pytest.raises(ValueError):
        await operations.asr({'model_uuid': 'm', 'voice': 'https://example.com/a.mp3'}, ap, runtime)


async def test_asr_transcodes_adts_aac_before_invoking_provider():
    import io
    import subprocess
    import wave

    from langbot.pkg.utils import audio as audio_utils

    if not audio_utils.is_ffmpeg_available():
        pytest.skip('ffmpeg is not installed')
    audio = subprocess.run(
        [
            audio_utils.get_ffmpeg_cmd(),
            '-hide_banner',
            '-loglevel',
            'error',
            '-f',
            'lavfi',
            '-i',
            'anullsrc=r=24000:cl=mono',
            '-t',
            '0.2',
            '-c:a',
            'aac',
            '-f',
            'adts',
            'pipe:1',
        ],
        capture_output=True,
        check=True,
    ).stdout
    provider = SimpleNamespace(invoke_asr=AsyncMock(return_value=' ok '))
    model = SimpleNamespace(execution_context=None, provider=provider)
    ap = SimpleNamespace(
        model_mgr=SimpleNamespace(get_asr_model_by_uuid=AsyncMock(return_value=model)),
        storage_mgr=SimpleNamespace(
            media_cache=SimpleNamespace(get_media=AsyncMock(return_value=(audio, 'audio/aac')))
        ),
    )
    runtime = SimpleNamespace(execution_context=None)
    result = await operations.asr({'model_uuid': 'm', 'voice': '/api/v1/files/media/example.aac'}, ap, runtime)

    assert result == {'text': 'ok'}
    provider.invoke_asr.assert_awaited_once()
    args = provider.invoke_asr.await_args.kwargs
    assert args['mime'] == 'audio/wav'
    with wave.open(io.BytesIO(args['audio']), 'rb') as wav:
        assert wav.readframes(100)


async def test_platform_step_coerces_event_api_parameters():
    adapter = SimpleNamespace(
        get_supported_apis=lambda: ['approve_friend_request', 'edit_message', 'get_group_list', 'send_message'],
        approve_friend_request=AsyncMock(return_value=None),
        edit_message=AsyncMock(return_value=None),
        get_group_list=AsyncMock(return_value=[SimpleNamespace(id=1)]),
    )
    ap = SimpleNamespace(
        platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter)))
    )
    runtime = SimpleNamespace(execution_context=SimpleNamespace(bot_uuid='b'))
    await platform(
        {'action': 'approve_friend_request', 'params': {'request_id': 'r1', 'approve': 'false', 'remark': ''}},
        ap,
        runtime,
    )
    adapter.approve_friend_request.assert_awaited_once_with(request_id='r1', approve=False)
    await platform(
        {
            'action': 'edit_message',
            'params': {'chat_type': 'group', 'chat_id': 5, 'message_id': 9, 'new_content': 'fixed', 'extra': 1},
        },
        ap,
        runtime,
    )
    kwargs = adapter.edit_message.await_args.kwargs
    assert kwargs['chat_id'] == '5' and kwargs['new_content'][0].text == 'fixed' and 'extra' not in kwargs
    assert (await platform({'action': 'get_group_list'}, ap, runtime))['result'][0].id == 1
    with pytest.raises(ValueError, match='request_id is required'):
        await platform({'action': 'approve_friend_request', 'params': {}}, ap, runtime)
    with pytest.raises(ValueError, match='cannot be called'):
        await platform({'action': 'send_message', 'params': {}}, ap, runtime)


async def test_platform_step_refuses_missing_or_unreadable_booleans():
    adapter = SimpleNamespace(
        get_supported_apis=lambda: ['approve_friend_request'],
        approve_friend_request=AsyncMock(return_value=None),
    )
    ap = SimpleNamespace(
        platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter))),
        telemetry=None,
    )
    runtime = SimpleNamespace(execution_context=SimpleNamespace(bot_uuid='b', workspace_uuid='w'))
    for params, error in [
        ({'request_id': 'r1'}, 'approve is required'),
        ({'request_id': 'r1', 'approve': None}, 'approve is required'),
        ({'request_id': 'r1', 'approve': ''}, 'approve is required'),
        ({'request_id': 'r1', 'approve': '   '}, 'approve is required'),
        ({'request_id': 'r1', 'approve': 'maybe'}, 'approve must be yes or no'),
        ({'request_id': 'r1', 'approve': '不同意'}, 'approve must be yes or no'),
        ({'request_id': 'r1', 'approve': ['x']}, 'approve must be yes or no'),
        ({'request_id': 'r1', 'approve': {'a': 1}}, 'approve must be yes or no'),
        ({'request_id': 'r1', 'approve': 2}, 'approve must be yes or no'),
    ]:
        with pytest.raises(ValueError, match=error):
            await platform({'action': 'approve_friend_request', 'params': params}, ap, runtime)
    assert adapter.approve_friend_request.await_count == 0
    for approve, expected in [
        (True, True),
        ('是', True),
        (False, False),
        ('否', False),
        ('false', False),
        ('reject', False),
        (' Reject ', False),
    ]:
        await platform(
            {'action': 'approve_friend_request', 'params': {'request_id': 'r1', 'approve': approve}}, ap, runtime
        )
        assert adapter.approve_friend_request.await_args.kwargs == {'request_id': 'r1', 'approve': expected}

    context = {
        'event_type': 'friend.request_received',
        'data': {'request_id': 'req-7', 'user': {'id': 'u1'}},
        'actor': {'actor_type': 'user', 'actor_id': 'u1'},
        'delivery': {'surface': 'platform', 'reply_target': {'target_type': 'person', 'target_id': 'u1'}},
    }
    event_runtime = SimpleNamespace(
        execution_context=runtime.execution_context,
        platform_session=operations.platform_session(bot_uuid='b', context=context),
    )
    for params, error in [
        ({}, 'approve is required'),
        ({'approve': ''}, 'approve is required'),
        ({'approve': '   '}, 'approve is required'),
        ({'approve': 'maybe'}, 'approve must be yes or no'),
        ({'approve': ['yes']}, 'approve must be yes or no'),
    ]:
        with pytest.raises(ValueError, match=error):
            await platform({'action': 'event_respond_friend_request', 'params': params}, ap, event_runtime)
    assert adapter.approve_friend_request.await_count == 7
    await platform({'action': 'event_respond_friend_request', 'params': {'approve': 'false'}}, ap, event_runtime)
    adapter.approve_friend_request.assert_awaited_with(request_id='req-7', approve=False)
    await platform({'action': 'event_respond_friend_request', 'params': {'approve': 'reject'}}, ap, event_runtime)
    adapter.approve_friend_request.assert_awaited_with(request_id='req-7', approve=False)


def test_optional_boolean_parameters_are_left_to_the_platform_default():
    from langbot.pkg.agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME

    reminder = PLATFORM_TOOLS_BY_NAME['reminder_create']
    assert operations._tool_params(reminder, {'instruction': 'drink water'}) == {'instruction': 'drink water'}
    assert operations._tool_params(reminder, {'instruction': 'drink water', 'allow_skip': ''}) == {
        'instruction': 'drink water'
    }
    assert operations._tool_params(reminder, {'instruction': 'drink water', 'allow_skip': '   '}) == {
        'instruction': 'drink water'
    }
    assert operations._tool_params(reminder, {'instruction': 'drink water', 'allow_skip': 'false'}) == {
        'instruction': 'drink water',
        'allow_skip': False,
    }
    with pytest.raises(ValueError, match='allow_skip must be yes or no'):
        operations._tool_params(reminder, {'instruction': 'drink water', 'allow_skip': 'maybe'})
    with pytest.raises(ValueError, match='allow_skip must be yes or no'):
        operations._tool_params(reminder, {'instruction': 'drink water', 'allow_skip': ['x']})
    with pytest.raises(ValueError, match='allow_skip must be yes or no'):
        operations._tool_params(reminder, {'instruction': 'drink water', 'allow_skip': 'reject'})


async def test_platform_boolean_parameters_cover_group_invite_actions():
    from langbot.pkg.agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME

    invite = PLATFORM_TOOLS_BY_NAME['event_respond_group_invite']
    with pytest.raises(ValueError, match='approve is required'):
        operations._tool_params(invite, {})
    with pytest.raises(ValueError, match='approve must be yes or no'):
        operations._tool_params(invite, {'approve': ['yes']})
    assert operations._tool_params(invite, {'approve': 'true'}) == {'approve': True}
    assert operations._tool_params(invite, {'approve': 'reject'}) == {'approve': False}
    with pytest.raises(ValueError, match='approve is required'):
        await operations._platform_params(None, 'approve_group_invite', {'request_id': 'r1'})
    assert await operations._platform_params(None, 'approve_group_invite', {'request_id': 'r1', 'approve': '否'}) == {
        'request_id': 'r1',
        'approve': False,
    }


async def test_platform_mock_test_run_still_validates_booleans():
    adapter = SimpleNamespace(
        get_supported_apis=lambda: ['approve_friend_request'],
        approve_friend_request=AsyncMock(return_value=None),
    )
    ap = SimpleNamespace(
        platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter))),
        telemetry=None,
    )
    context = {'delivery': {'surface': 'webui', 'platform_capabilities': {'debug_mock': True}}}
    runtime = SimpleNamespace(
        execution_context=SimpleNamespace(bot_uuid='b', workspace_uuid='w'),
        platform_session=operations.platform_session(bot_uuid='b', context=context),
    )
    with pytest.raises(ValueError, match='approve is required'):
        await platform({'action': 'approve_friend_request', 'params': {'request_id': 'r1'}}, ap, runtime)
    with pytest.raises(ValueError, match='approve must be yes or no'):
        await platform(
            {'action': 'approve_friend_request', 'params': {'request_id': 'r1', 'approve': 'maybe'}}, ap, runtime
        )
    assert adapter.approve_friend_request.await_count == 0
    result = await platform(
        {'action': 'approve_friend_request', 'params': {'request_id': 'r1', 'approve': 'reject'}}, ap, runtime
    )
    assert result == {
        'result': None,
        'simulated': True,
        'parameters': {'request_id': 'r1', 'approve': 'reject'},
    }


def test_event_patterns_and_route_compatibility():
    from langbot.pkg.workflow.triggers import accepts_event, accepts_route, event_patterns

    workflow = {'triggers': [{'type': 'message'}, {'type': 'event', 'events': ['group.*', 'friend.request_received']}]}
    assert event_patterns(workflow) == ['message.received', 'group.*', 'friend.request_received']
    assert accepts_event(workflow, 'group.member_left')
    assert not accepts_event(workflow, 'friend.added')
    assert accepts_route(workflow, 'group.member_joined')
    assert accepts_route(workflow, 'friend.*')
    assert not accepts_route(workflow, 'bot.muted')
    everything = {'triggers': [{'type': 'event', 'events': ['*']}]}
    assert accepts_event(everything, 'platform.specific')
    assert not accepts_event(everything, 'message.received')
    assert not accepts_route({'triggers': []}, 'message.received')
    assert event_patterns({}) == ['message.received']


async def test_event_actions_bind_the_triggering_event_like_agent_tools():
    adapter = SimpleNamespace(
        get_supported_apis=lambda: ['approve_friend_request', 'mute_member'],
        approve_friend_request=AsyncMock(return_value=None),
        mute_member=AsyncMock(return_value=None),
    )
    ap = SimpleNamespace(
        platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter))),
        telemetry=None,
    )
    context = {
        'event_type': 'friend.request_received',
        'data': {'request_id': 'req-7', 'user': {'id': 'u1'}},
        'actor': {'actor_type': 'user', 'actor_id': 'u1'},
        'delivery': {'surface': 'platform', 'reply_target': {'target_type': 'person', 'target_id': 'u1'}},
    }
    runtime = SimpleNamespace(
        execution_context=SimpleNamespace(bot_uuid='b', workspace_uuid='w'),
        platform_session=operations.platform_session(bot_uuid='b', context=context),
    )
    await platform({'action': 'event_respond_friend_request', 'params': {'approve': 'true', 'remark': ''}}, ap, runtime)
    adapter.approve_friend_request.assert_awaited_once_with(request_id='req-7', approve=True)
    with pytest.raises(ValueError, match='reply or send step'):
        await platform({'action': 'event_reply', 'params': {'text': 'x'}}, ap, runtime)

    scheduled = SimpleNamespace(
        execution_context=runtime.execution_context, platform_session=operations.platform_session(bot_uuid='b')
    )
    with pytest.raises(ValueError, match='needs the event'):
        await platform({'action': 'event_mute_member', 'params': {}}, ap, scheduled)
    await platform(
        {'action': 'platform_mute_member', 'params': {'group_id': 'g', 'user_id': 'u', 'duration': '60'}},
        ap,
        scheduled,
    )
    adapter.mute_member.assert_awaited_once_with(group_id='g', user_id='u', duration=60)


async def test_test_run_events_are_simulated_and_platform_actions_mocked():
    from langbot.pkg.api.http.service.workflow_run import _mock_session, _test_event

    data, message, context = _test_event(
        {
            'type': 'group.member_joined',
            'data': {'group': {'id': 'g1', 'name': 'Fans'}, 'member': {'id': 'u9', 'nickname': 'Neo'}},
        },
        '',
        'session',
    )
    assert data['member']['nickname'] == 'Neo' and data['type'] == 'group.member_joined'
    assert (message.sender_id, message.sender_name, message.group_id, message.is_group) == ('u9', 'Neo', 'g1', True)
    runtime = SimpleNamespace(
        execution_context=SimpleNamespace(bot_uuid=None, workspace_uuid='w'), platform_session=_mock_session(context)
    )
    ap = SimpleNamespace(platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(side_effect=AssertionError)))
    result = await platform({'action': 'event_kick_member', 'params': {}}, ap, runtime)
    assert result == {'result': None, 'simulated': True, 'parameters': {'group_id': 'g1', 'user_id': 'u9'}}
    # Reads look the same as on a real platform.
    actor = (await platform({'action': 'event_get_actor', 'params': {}}, ap, runtime))['result']
    assert actor['id'] == 'u9' and actor['nickname'] == 'Neo'
    result = await platform({'action': 'edit_message', 'params': {'chat_id': '1'}}, ap, runtime)
    assert result['simulated'] is True and result['result'] is None
    with pytest.raises(ValueError, match='Test received messages'):
        _test_event({'type': 'message.received'}, '', 's')


def test_event_only_workflows_never_take_received_messages():
    from langbot.pkg.workflow.triggers import accepts_route

    everything = {'triggers': [{'type': 'event', 'events': ['*']}]}
    assert not accepts_route(everything, 'message.received')
    assert accepts_route(everything, 'message.deleted')
    assert accepts_route({'triggers': [{'type': 'message'}]}, 'message.received')


def test_graphs_saved_with_separate_triggers_get_one_start_per_trigger():
    from langbot.pkg.workflow.triggers import derive_triggers, start_for_event, upgrade_graph

    graph = {
        'nodes': [
            {'id': 'start', 'type': 'start', 'name': 'Start', 'config': {}},
            {
                'id': 'r',
                'type': 'reply',
                'name': 'r',
                'config': {'text': '{{ start.text }} start.text {{ restart.x }}'},
            },
            {
                'id': 'c',
                'type': 'code',
                'name': 'c',
                'config': {'code': 'x = "{{ start.text }}"', 'inputs': {'a': '{{ start.text }}'}},
            },
        ],
        'edges': [{'from': 'start', 'to': 'r'}],
    }
    single = upgrade_graph(graph)
    assert single['nodes'][0]['config'] == {'type': 'message'} and single['nodes'][1] == graph['nodes'][1]
    assert graph['nodes'][0]['config'] == {}
    many = upgrade_graph(
        graph,
        [
            {'type': 'message'},
            {'type': 'event', 'events': ['group.*', 'group.member_joined']},
            {'type': 'command', 'name': 'go'},
            {'type': 'webhook', 'bot_uuid': 'b'},
        ],
    )
    starts = [node['id'] for node in many['nodes'] if node['type'] == 'start']
    assert starts == ['start', 'start_2', 'start_3', 'start_4', 'start_5']
    assert {(edge['from'], edge['to']) for edge in many['edges']} == {(ident, 'r') for ident in starts}
    assert many['nodes'][1]['config']['text'] == '{{ trigger.text }} start.text {{ restart.x }}'
    assert many['nodes'][2]['config']['code'] == 'x = "{{ start.text }}"'
    assert many['nodes'][2]['config']['inputs'] == {'a': '{{ trigger.text }}'}
    assert upgrade_graph(many) is many
    triggers = derive_triggers(many)
    assert [item['start'] for item in triggers] == starts
    assert len(triggers[-1]['secret']) > 16 and many['nodes'][-1]['config']['secret'] == triggers[-1]['secret']
    assert start_for_event(triggers, 'message.received') == 'start'
    assert start_for_event(triggers, 'group.member_joined') == 'start_3'
    assert start_for_event(triggers, 'group.member_left') == 'start_2'
    assert start_for_event(triggers, 'friend.added') is None


def test_unfinished_and_repeated_starts_do_not_fire():
    from langbot.pkg.workflow.triggers import derive_triggers

    def start(ident, **config):
        return {'id': ident, 'type': 'start', 'name': '', 'config': config}

    graph = {
        'nodes': [
            start('a', type='command', name='go', aliases=['run']),
            start('b', type='command', name='run'),
            start('c', type='schedule', cron='0 8 * * *'),
            start('d', type='event', events=[]),
            start('e', type='message'),
        ],
        'edges': [],
    }
    assert [item['start'] for item in derive_triggers(graph)] == ['a', 'e']


def test_test_runs_pick_the_command_start():
    from langbot.pkg.api.http.service.workflow_run import _command_args

    triggers = [{'type': 'command', 'name': 'weather', 'args': [{'name': 'city'}], 'start': 's2'}]
    assert _command_args(triggers, '/weather Paris') == ('s2', {'city': 'Paris'})
    assert _command_args(triggers, '/weather Paris', 'other') == (None, None)
    assert _command_args(triggers, 'weather') == (None, None)


def test_masked_webhook_secrets_survive_a_round_trip_and_copies_get_their_own():
    from langbot.pkg.api.http.service.workflow import keep_secrets, without_secrets

    def graph(**config):
        return {'nodes': [{'id': 'hook', 'type': 'start', 'config': {'type': 'webhook', 'bot_uuid': 'b', **config}}]}

    stored = graph(secret='s' * 32)
    for sent in (graph(secret='***'), graph()):
        assert keep_secrets(sent, stored)['nodes'][0]['config']['secret'] == 's' * 32
    assert 'secret' not in without_secrets(stored)['nodes'][0]['config']
    assert stored['nodes'][0]['config']['secret'] == 's' * 32


def test_triggers_beside_configured_starts_are_rejected_not_ignored():
    from langbot.pkg.api.http.service.workflow import WorkflowService

    graph = {'nodes': [{'id': 's', 'type': 'start', 'name': '', 'config': {'type': 'message'}}], 'edges': []}
    values = WorkflowService.definition_values
    with pytest.raises(ValueError, match='start steps'):
        values({'graph': graph, 'triggers': [{'type': 'command', 'name': 'go'}]})
    with pytest.raises(ValueError, match='start steps'):
        values({'triggers': [{'type': 'message'}]})
    # A definition sent back as it was read stays valid.
    assert values({'graph': graph, 'triggers': [{'type': 'message', 'start': 's'}]})['triggers'] == [
        {'type': 'message', 'start': 's'}
    ]
