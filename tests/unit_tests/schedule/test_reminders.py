"""Reminders set inside a chat (run-scoped Unified API operations and /remind)."""

from __future__ import annotations

import datetime as dt
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from hypothesis import example, given, strategies as st
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner import platform_tools
from langbot.pkg.agent.runner.platform_tools import execute_platform_tool, resolve_agent_platform_tool_names
from langbot.pkg.agent.schedule_event import build_schedule_event
from langbot.pkg.api.application.api import ApplicationAPI
from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.service.schedule import ScheduleService
from langbot.pkg.api.http.service.schedule_reminder import ReminderDenied, ReminderScope, ReminderService
from langbot.pkg.command import builtin
from langbot.pkg.entity.persistence import agent_run, monitoring, user  # noqa: F401
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from langbot.pkg.persistence.tenant_uow import TenantUnitOfWork
from langbot.pkg.platform.schedule_conversation import ConversationScheduledExecutor, _Skip
from langbot.pkg.schedule import reminders
from langbot.pkg.schedule.schemas import ReminderSpec
from langbot.pkg.schedule.spi import ScheduledExecutionContext

WORKSPACE = '00000000-0000-0000-0000-00000000000a'
NOW = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)


def _session(*, target_type='person', target_id='u1', actor='u1', event_type='message.received', data=None, **auth):
    return {
        'run_id': 'run-1',
        'trigger_actor': actor,
        'authorization': {
            'workspace_id': WORKSPACE,
            'bot_id': 'bot',
            'processor_type': 'agent',
            'processor_id': 'agent-1',
            'platform_context': {
                'event_type': event_type,
                'data': data or {},
                'actor': {'actor_id': actor},
                'delivery': {
                    'surface': 'platform',
                    'reply_target': {'target_type': target_type, 'target_id': target_id},
                },
            },
            **auth,
        },
    }


@pytest.fixture
async def env(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/r.db')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(
            sa.insert(Workspace).values(uuid=WORKSPACE, instance_uuid='instance', name='W', slug='w')
        )

    @asynccontextmanager
    async def tenant_uow(workspace_uuid):
        async with TenantUnitOfWork(engine, workspace_uuid) as uow:
            yield uow

    @asynccontextmanager
    async def tenant_scope(workspace_uuid):
        yield

    sessions = {}

    async def get(run_id):
        return sessions.get(run_id)

    repository = SchedulerRepository(engine)
    ap = SimpleNamespace(
        persistence_mgr=SimpleNamespace(tenant_uow=tenant_uow, tenant_scope=tenant_scope, get_db_engine=lambda: engine),
        instance_config=SimpleNamespace(data={}),
        deployment=SimpleNamespace(mode='local'),
        scheduler_mgr=SimpleNamespace(repository=repository),
        cmd_mgr=SimpleNamespace(is_admin=AsyncMock(return_value=False)),
        agent_run_orchestrator=SimpleNamespace(_session_registry=SimpleNamespace(get=get)),
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(
                return_value=SimpleNamespace(instance_uuid='instance', placement_generation=1)
            )
        ),
        sessions=sessions,
    )
    ap.schedule_service = ScheduleService(ap, repository=repository)
    ap.application_api = ApplicationAPI(ap)
    yield ap, repository
    await engine.dispose()


async def _tool(ap, name, args, session=None):
    session = session or _session()
    ap.sessions[session['run_id']] = session
    return await execute_platform_tool(ap, None, session, name, args)


def _scope(**values):
    return ReminderScope(
        **{
            'workspace_uuid': WORKSPACE,
            'bot_uuid': 'bot',
            'target_type': 'group',
            'target_id': 'g1',
            'actor_id': 'u1',
            'is_admin': False,
            **values,
        }
    )


async def test_tool_sets_a_reminder_in_the_chat_of_its_run(env):
    ap, repository = env
    result = await _tool(
        ap, 'reminder_create', {'instruction': 'Drink water', 'after': 'PT5M', 'user_request_excerpt': '提醒我喝水'}
    )
    assert 'is set' in result['reminder']['confirmation']
    (task,) = await repository.list_tasks(WORKSPACE)
    assert (task.owner_type, task.owner_ref, task.schedule_type) == ('conversation', 'bot:person_u1', 'once')
    spec = task.action_spec_json
    assert spec['target'] == {'target_type': 'person', 'target_id': 'u1'}
    assert spec['processor'] == {'mode': 'agent', 'agent_uuid': 'agent-1'}
    # An agent's note is never a developer instruction.
    assert spec['instruction_author'] == 'agent'
    assert spec['reminder']['creator_id'] == 'u1'
    assert abs((task.run_at - dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)).total_seconds() - 300) < 10

    listed = await _tool(ap, 'reminder_list', {})
    assert [item['id'] for item in listed['reminders']] == [result['reminder']['id']]
    assert await _tool(ap, 'reminder_cancel', {'reminder_id': result['reminder']['id']}) == {'cancelled': 1}
    assert (await _tool(ap, 'reminder_list', {}))['reminders'] == []


async def test_invalid_reminder_times_leave_no_tasks(env):
    ap, repository = env
    for fields in [
        {'after': 'P1DT'},
        {'after': 'PT0S'},
        {'after': 'P366DT1S'},
        {'cron': '0 9 * * FRI-MON'},
        {'cron': '0 9 * * SUN-TUE/0'},
    ]:
        with pytest.raises(ApplicationAPIException) as exc:
            await _tool(ap, 'reminder_create', {'instruction': 'Drink water', **fields})
        assert exc.value.error.code == 'invalid_input', fields
        assert await repository.list_tasks(WORKSPACE, include_archived=True) == []


async def test_a_run_cannot_name_or_see_another_chat(env):
    ap, _ = env
    await _tool(ap, 'reminder_create', {'instruction': 'mine', 'after': 'PT5M'})
    other = {**_session(target_id='u2', actor='u2'), 'run_id': 'run-2'}
    assert (await _tool(ap, 'reminder_list', {}, other))['reminders'] == []
    with pytest.raises(ApplicationAPIException, match='own chat'):
        await ap.application_api.execute_for_run(other, 'schedule.reminder.list', {'conversation_id': 'person_u1'})
    for extra in ({'target_id': 'u1'}, {'bot_uuid': 'x'}):
        with pytest.raises(ValueError, match='Unexpected parameters'):
            await _tool(ap, 'reminder_create', {'instruction': 'x', 'after': 'PT5M', **extra}, other)
    with pytest.raises(ApplicationAPIException):
        await ap.application_api.execute_for_run(
            other, 'schedule.reminder.create', {'instruction': 'x', 'after': 'PT5M', 'target_id': 'u1'}
        )


async def test_only_reminder_operations_run_without_a_grant(env):
    ap, _ = env
    for operation in ('schedule.create', 'schedule.delete', 'bot.delete'):
        with pytest.raises(Exception, match=operation.replace('.', r'\.')):
            await ap.application_api.execute_for_run(_session(), operation, {})


@pytest.mark.parametrize(
    'session',
    [
        _session(workspace_id='other'),
        _session(processor_id='someone-else'),
        _session(bot_id=None),
        _session(target_type='channel'),
    ],
)
async def test_the_frozen_run_decides_whether_there_is_a_chat(env, session):
    ap, repository = env
    ap.sessions['run-1'] = session
    with pytest.raises(ReminderDenied):
        await ReminderService(ap).scope_for_run(WORKSPACE, 'run-1', processor_uuid='agent-1')
    with pytest.raises(ReminderDenied):
        await ReminderService(ap).scope_for_run(WORKSPACE, 'gone', processor_uuid='agent-1')


async def test_debug_chat_cannot_set_reminders(env):
    ap, _ = env
    session = _session()
    session['authorization']['platform_context']['delivery']['surface'] = 'webui'
    ap.sessions['run-1'] = session
    with pytest.raises(ReminderDenied):
        await ReminderService(ap).scope_for_run(WORKSPACE, 'run-1', processor_uuid='agent-1')


async def test_chat_runs_keep_their_chat_as_processor(env):
    ap, _ = env
    ap.sessions['run-1'] = _session(processor_type='pipeline', processor_id='chat-1')
    scope = await ReminderService(ap).scope_for_run(WORKSPACE, 'run-1', processor_uuid='chat-1')
    assert scope.processor == {'mode': 'pipeline', 'pipeline_uuid': 'chat-1'}


async def test_group_members_set_only_one_time_reminders_and_manage_their_own(env):
    ap, _ = env
    service = ReminderService(ap)
    own = await service.create(_scope(), instruction='once', after='PT1H')
    with pytest.raises(ReminderDenied, match='administrators'):
        await service.create(_scope(), instruction='daily', cron='0 7 * * *')
    admin = _scope(actor_id='boss', is_admin=True)
    daily = await service.create(admin, instruction='daily', cron='0 7 * * *')
    with pytest.raises(ReminderDenied):
        await service.cancel(_scope(), daily['id'])
    with pytest.raises(ReminderDenied):
        # An unknown requester owns nothing.
        await service.cancel(_scope(actor_id=None), own['id'])
    assert await service.cancel(_scope(), 'all') == 1
    assert [item['id'] for item in await service.list(_scope())] == [daily['id']]
    assert await service.cancel(admin, 'all') == 1


async def test_group_admin_comes_from_bot_administrators(env):
    ap, _ = env
    ap.cmd_mgr.is_admin.return_value = True
    ap.sessions['run-1'] = _session(target_type='group', target_id='g1', actor='boss')
    scope = await ReminderService(ap).scope_for_run(WORKSPACE, 'run-1', processor_uuid='agent-1')
    assert scope.is_admin
    ap.cmd_mgr.is_admin.assert_awaited_with(WORKSPACE, 'bot', 'group', 'g1', 'boss')


async def test_reminders_do_not_breed(env):
    ap, _ = env

    def scheduled(depth):
        return _session(event_type='schedule.triggered', actor='scheduler', data={'schedule': {'trigger_depth': depth}})

    for depth in (0, 1):
        ap.sessions['run-1'] = scheduled(depth)
        scope = await ReminderService(ap).scope_for_run(WORKSPACE, 'run-1', processor_uuid='agent-1')
        assert (scope.chain_depth, scope.actor_id) == (depth + 1, None)
        await ReminderService(ap).create(scope, instruction='again', after='PT5M')
    with pytest.raises(ApplicationAPIException, match='keep setting'):
        await _tool(ap, 'reminder_create', {'instruction': 'again', 'after': 'PT5M'}, scheduled(2))


async def test_limits(env, monkeypatch):
    ap, repository = env
    service = ReminderService(ap)
    scope = _scope(target_type='person')
    monkeypatch.setattr(reminders, 'MAX_PER_CONVERSATION', 2)
    for _ in range(2):
        await service.create(scope, instruction='x', after='PT5M')
    with pytest.raises(ValueError, match='already has 2'):
        await service.create(scope, instruction='x', after='PT5M')
    monkeypatch.setattr(reminders, 'MAX_PER_WORKSPACE', 2)
    with pytest.raises(ValueError, match='workspace'):
        await service.create(_scope(target_type='person', target_id='other'), instruction='x', after='PT5M')
    # Finished reminders do not pile up.
    monkeypatch.setattr(reminders, 'MAX_PER_WORKSPACE', 1000)
    monkeypatch.setattr('langbot.pkg.api.http.service.schedule_reminder.KEEP_FINISHED', 3)
    for _ in range(6):
        await service.cancel(scope, 'all')
        await service.create(scope, instruction='x', after='PT5M')
    assert len(await repository.list_tasks(WORKSPACE, include_archived=True)) <= 5


async def test_reminders_do_not_use_up_configured_schedules(env):
    ap, _ = env
    await ReminderService(ap).create(_scope(), instruction='x', after='PT5M')
    ap.schedule_service.max_tasks = 1
    task = {
        'name': 'n',
        'schedule_type': 'interval',
        'interval_seconds': 600,
        'action_spec': {'type': 'agent', 'agent_uuid': 'a', 'prompt_template': 'p'},
    }
    await ap.schedule_service.create(WORKSPACE, task)
    with pytest.raises(ValueError, match='Maximum'):
        await ap.schedule_service.create(WORKSPACE, task)


def _when(**values):
    return reminders.reminder_schedule(
        **{'at': None, 'after': None, 'every_minutes': None, 'cron': None, 'timezone_name': 'Asia/Shanghai', **values},
        now=NOW,
    )


@given(st.integers(0, 366), st.integers(0, 23), st.integers(0, 59), st.integers(0, 59))
@example(1, 0, 0, 0)
@example(0, 0, 0, 0)
@example(366, 0, 0, 0)
@example(366, 0, 0, 1)
@example(365, 23, 59, 59)
def test_duration_components_and_reminder_window(days, hours, minutes, seconds):
    date = f'{days}D' if days else ''
    time = ''.join(f'{n}{unit}' for n, unit in [(hours, 'H'), (minutes, 'M'), (seconds, 'S')] if n)
    value = f'P{date}T{time}' if time else f'P{days}D'
    delta = dt.timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    for form in (value, f' {value.lower()} '):
        assert reminders.parse_duration(form) == delta
        if dt.timedelta() < delta <= dt.timedelta(days=366):
            assert _when(after=form)['run_at'] == NOW + delta
        else:
            with pytest.raises(ValueError):
                _when(after=form)


@given(st.none() | st.integers(0, 366), st.integers(1, 999), st.sampled_from('HMS'))
@example(1, 2, 'H')
@example(None, 5, 'M')
def test_duration_rejects_damaged_time_components(days, amount, unit):
    prefix = 'P' if days is None else f'P{days}D'
    valid = f'{prefix}T{amount}{unit}'
    for damaged in (
        prefix + 'T',
        prefix + 't ',
        valid[:-1],
        valid.replace('T', ''),
        valid.replace('T', 'TT'),
        valid + unit,
        valid + f'{amount}{unit}',
        prefix + 'T' + unit,
        prefix + f'T{amount}S1M',
        prefix + f'T-{amount}{unit}',
        prefix + f'T{amount}.5{unit}',
    ):
        with pytest.raises(ValueError, match='ISO 8601'):
            reminders.parse_duration(damaged)


def test_saying_when():
    # 07:00 in Shanghai is 23:00 UTC the day before.
    assert _when(at='2026-12-02T07:00')['run_at'] == dt.datetime(2026, 12, 1, 23, 0, tzinfo=dt.timezone.utc)
    assert _when(at='2026-12-02T07:00+00:00')['run_at'].hour == 7
    assert _when(after='PT90S')['run_at'] == NOW + dt.timedelta(seconds=90)
    assert _when(after='P1DT2H')['run_at'] == NOW + dt.timedelta(days=1, hours=2)
    assert _when(every_minutes=120)['interval_seconds'] == 7200
    assert _when(cron='0 7 * * *')['timezone'] == 'Asia/Shanghai'
    assert _when(cron='0 9 1 * *')['schedule_type'] == 'cron'
    # Five minutes is the shortest repeat.
    assert _when(every_minutes=5)['interval_seconds'] == 300
    assert _when(cron='*/5 * * * *')['schedule_type'] == 'cron'


@pytest.mark.parametrize(
    'values',
    [
        {},
        {'after': 'PT5M', 'cron': '0 7 * * *'},
        {'after': 'P'},
        {'after': 'P1DT'},
        {'after': '5 minutes'},
        {'after': 'PT0S'},
        {'at': '2026-12-01T19:00'},  # 11:00 UTC, already past
        {'at': 'tomorrow'},
        {'at': '2030-01-01T00:00'},
        {'every_minutes': 4},
        {'cron': '*/4 * * * *'},
        {'cron': '0,4 9 * * 1'},
        {'cron': '0,4 9 1 * *'},
        {'cron': 'nonsense'},
        {'after': 'PT5M', 'timezone_name': 'Mars/Olympus'},
    ],
)
def test_bad_times_are_refused(values):
    with pytest.raises(ValueError):
        _when(**values)


def test_quiet_hours():
    night = dt.datetime(2026, 12, 1, 16, 30, tzinfo=dt.timezone.utc)  # 00:30 in Shanghai
    assert reminders.in_quiet_hours(reminders.parse_quiet_hours(None), 'Asia/Shanghai', night)
    assert not reminders.in_quiet_hours(reminders.parse_quiet_hours(None), 'UTC', night)
    assert not reminders.in_quiet_hours(reminders.parse_quiet_hours('off'), 'Asia/Shanghai', night)
    assert reminders.in_quiet_hours(reminders.parse_quiet_hours('00:00-01:00'), 'Asia/Shanghai', night)
    assert reminders.parse_quiet_hours('99:00-07:00') == reminders.DEFAULT_QUIET_HOURS


async def test_only_open_ended_repetition_respects_quiet_hours(env):
    ap, repository = env
    service, scope = ReminderService(ap), _scope(target_type='person')
    for when, quiet in (({'every_minutes': 120}, True), ({'cron': '0 6 * * *'}, False), ({'after': 'PT5M'}, False)):
        created = await service.create(scope, instruction='x', **when)
        task = await repository.get_task(WORKSPACE, created['task_uuid'])
        assert task.action_spec_json['reminder']['quiet_hours'] is quiet


def _execution(**values):
    return ScheduledExecutionContext(
        **{
            'workspace_uuid': WORKSPACE,
            'task_uuid': 't',
            'run_uuid': 'r',
            'occurrence_key': 'o',
            'trigger_source': 'schedule',
            'scheduled_for': NOW,
            **values,
        }
    )


async def test_due_reminders_honour_quiet_hours_and_expiry(env, monkeypatch):
    ap, repository = env
    executor = ConversationScheduledExecutor(ap, delivery_service=SimpleNamespace())
    monkeypatch.setattr('langbot.pkg.platform.schedule_conversation.in_quiet_hours', lambda *_: True)
    with pytest.raises(_Skip, match='quiet_hours'):
        await executor._check_reminder(_execution(), ReminderSpec(quiet_hours=True))
    await executor._check_reminder(_execution(), ReminderSpec(quiet_hours=False))
    await executor._check_reminder(_execution(trigger_source='manual'), ReminderSpec(quiet_hours=True))

    created = await ReminderService(ap).create(_scope(), instruction='x', after='PT5M')
    with pytest.raises(_Skip, match='reminder_expired'):
        await executor._check_reminder(
            _execution(task_uuid=created['task_uuid']), ReminderSpec(expires_at='2020-01-01T00:00:00+00:00')
        )
    assert (await repository.get_task(WORKSPACE, created['task_uuid'])).archive_reason == 'reminder_expired'


async def test_a_reminder_whose_processor_is_gone_follows_the_route():
    ap = SimpleNamespace(
        agent_service=SimpleNamespace(get_agent=AsyncMock(return_value=None)),
        pipeline_service=SimpleNamespace(get_pipeline=AsyncMock(return_value=None)),
    )
    executor = ConversationScheduledExecutor(ap, delivery_service=SimpleNamespace())
    bot = SimpleNamespace(
        bot_entity=SimpleNamespace(uuid='bot'),
        diagnose_eba_event_binding=lambda *_: ({'target_type': 'agent', 'target_uuid': 'routed'}, None),
    )
    for fixed in ({'agent_uuid': 'gone', 'pipeline_uuid': None}, {'agent_uuid': None, 'pipeline_uuid': 'gone'}):
        target = await executor._target(None, bot, 'person', 'u1', fallback=True, **fixed)
        assert (target.kind, target.uuid) == ('agent', 'routed')
    ap.pipeline_service.get_pipeline.return_value = {'uuid': 'chat'}
    target = await executor._target(None, bot, 'person', 'u1', agent_uuid=None, pipeline_uuid='chat', fallback=True)
    assert (target.kind, target.uuid, target.route) == ('pipeline', 'chat', None)


def _member():
    return RequestContext(
        instance_uuid='instance',
        placement_generation=1,
        request_id='q',
        auth_type='user',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='a'),
        workspace=WorkspaceContext(WORKSPACE, None, None, frozenset({'resource.view', 'resource.manage'})),
    )


async def test_members_list_and_cancel_but_cannot_create(env):
    ap, _ = env
    service = ReminderService(ap)
    one = await service.create(_scope(), instruction='x', after='PT5M')
    await service.create(_scope(bot_uuid='bot2'), instruction='y', after='PT5M')
    api = ap.application_api
    listed = await api.execute('schedule.reminder.list', _member(), {'bot_uuid': 'bot'})
    assert [item['id'] for item in listed['reminders']] == [one['id']]
    assert len((await api.execute('schedule.reminder.list', _member(), {}))['reminders']) == 2
    assert await api.execute('schedule.reminder.cancel', _member(), {'reminder_id': one['id']}) == {'cancelled': 1}
    with pytest.raises(ApplicationAPIException):
        await api.execute('schedule.reminder.create', _member(), {'instruction': 'x', 'after': 'PT5M'})


async def test_editing_an_agents_reminder_does_not_raise_its_trust(env):
    ap, repository = env
    created = await ReminderService(ap).create(_scope(target_type='person'), instruction='x', every_minutes=60)
    ap.bot_service = SimpleNamespace(get_bot=lambda *a, **k: {'uuid': 'bot'})
    await ap.schedule_service.update(_member(), created['task_uuid'], {'interval_seconds': 7200})
    spec = (await repository.get_task(WORKSPACE, created['task_uuid'])).action_spec_json
    assert spec['instruction_author'] == 'agent' and spec['reminder']['creator_id'] == 'u1'
    # Writing new words makes them the member's own; reminder facts still come from the run.
    action = {**spec, 'instruction': 'rewritten', 'reminder': {'chain_depth': 0, 'creator_id': 'forged'}}
    await ap.schedule_service.update(_member(), created['task_uuid'], {'action_spec': action})
    spec = (await repository.get_task(WORKSPACE, created['task_uuid'])).action_spec_json
    assert spec['instruction_author'] == 'member' and spec['reminder']['creator_id'] == 'u1'
    # New tasks cannot smuggle reminder facts in either.
    made = await ap.schedule_service.create(
        _member(), {'name': 'n', 'schedule_type': 'interval', 'interval_seconds': 600, 'action_spec': action}
    )
    assert made['action_spec'].get('reminder') is None


def test_the_processor_switch_and_the_platform_decide_whether_the_tools_exist():
    names = set(platform_tools.REMINDER_OPERATIONS)
    assert names <= set(resolve_agent_platform_tool_names({}, 'message.received'))
    assert not names & set(resolve_agent_platform_tool_names({'allow_reminders': False}, 'message.received'))
    assert not names & set(resolve_agent_platform_tool_names({}, 'group.member_joined'))

    def offered(apis):
        event = build_schedule_event(
            workspace_uuid=WORKSPACE,
            task_uuid='t',
            run_uuid='r',
            task_name='n',
            trigger_source='schedule',
            scheduled_for=NOW,
            timezone_name='UTC',
            instruction='x',
            bot_uuid='bot',
            target_type='person',
            target_id='u1',
        )
        event.delivery.platform_capabilities = {'supported_apis': apis}
        resources, _ = platform_tools.build_platform_tool_resources(event, sorted(names), ['call'])
        return {item['tool_name'] for item in resources}

    assert offered(['send_message']) == names
    assert offered(['reply_message']) == set()


async def test_remind_command(env):
    ap, _ = env
    service = ReminderService(ap)
    mine = await service.create(_scope(), instruction='drink water', after='PT5M')
    theirs = await service.create(_scope(actor_id='u2'), instruction='stand up', after='PT5M')
    bot = SimpleNamespace(
        ap=ap, execution_context=SimpleNamespace(workspace_uuid=WORKSPACE), bot_entity=SimpleNamespace(uuid='bot')
    )
    query = SimpleNamespace(launcher_type=SimpleNamespace(value='group'), launcher_id='g1', sender_id='u1')

    async def run(text, admin=False):
        return await builtin._remind(bot, query, text, admin, '/')

    listing = await run('remind')
    assert mine['id'] in listing and theirs['id'] in listing and 'drink water' in listing
    assert 'yourself' in await run(f'remind cancel {theirs["id"]}')
    assert 'No such reminder' in await run('remind cancel ffffffff')
    assert 'Usage' in await run('remind nonsense')
    assert 'Paused 1' in await run('remind off')
    assert 'Resumed 1' in await run('remind on')
    assert 'Cancelled 1' in await run('remind cancel all')
    assert 'Cancelled 1' in await run(f'remind cancel {theirs["id"]}', admin=True)
    assert 'No reminders' in await run('remind')


def test_every_command_string_is_translated():
    import pathlib

    import langbot.pkg.i18n as i18n

    for path in (pathlib.Path(i18n.__file__).parent / 'locales').glob('*.json'):
        catalog = json.loads(path.read_text())
        for key in ('No reminders in this chat', 'Cancelled {count} reminder(s)'):
            assert key in catalog
