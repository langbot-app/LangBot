"""Workspace failure alerts against a real SQLite schema.

Signals are fed straight into the worker's handler and the periodic pass is
called directly, so thresholds, incident dedupe, delivery claims, reminders,
resolution and every notification channel are exercised end to end.
"""

from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.alerts import service as alert_module
from langbot.pkg.alerts.service import AlertService
from langbot.pkg.core.app import Application
from langbot.pkg.entity.persistence import alert as alert_entity
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.webhook import Webhook
from langbot.pkg.entity.persistence.workspace import WorkspaceMembership
from langbot.pkg.notification.email import EmailSendResult
from langbot.pkg.telemetry import heartbeat, usage

pytestmark = pytest.mark.asyncio

WS = '00000000-0000-0000-0000-0000000000a1'
OWNER = '00000000-0000-0000-0000-0000000000b1'
ADMIN = '00000000-0000-0000-0000-0000000000b2'
VIEWER = '00000000-0000-0000-0000-0000000000b3'


class _Persistence:
    def __init__(self, engine) -> None:
        self.engine = engine

    async def execute_async(self, *args, **kwargs):
        async with self.engine.connect() as connection:
            result = await connection.execute(*args, **kwargs)
            await connection.commit()
            return result


class _Email:
    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.sent: list[dict] = []

    def capability(self):
        return {'enabled': self.enabled, 'provider': 'smtp' if self.enabled else None}

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        return EmailSendResult(status='sent', provider='smtp')


class _Space:
    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.calls: list[tuple[str, dict]] = []

    async def get_valid_access_token(self, login: str):
        return f'token-for-{login}'

    async def send_alert_email(self, token: str, payload: dict):
        self.calls.append((token, payload))
        return self.status, {'msg': 'quota' if self.status == 429 else ''}


class _Pusher:
    def __init__(self) -> None:
        self.events: list[tuple[list, dict]] = []

    async def deliver_event(self, webhooks, payload):
        self.events.append((webhooks, payload))
        return [True] * len(webhooks)


@pytest.fixture
async def env(tmp_path, monkeypatch):
    usage._workspaces.clear()
    monkeypatch.setattr(alert_module, 'FIRED_GRACE_SECONDS', 0)
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "alerts.db"}')
    tables = [
        Base.metadata.tables[name]
        for name in (
            'users',
            'workspace_memberships',
            'webhooks',
            'alert_settings',
            'alert_incidents',
            'alert_deliveries',
        )
    ]
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
        for uuid, email, account_type in (
            (OWNER, 'owner@example.com', 'local'),
            (ADMIN, 'admin@example.com', 'space'),
            (VIEWER, 'viewer@example.com', 'local'),
        ):
            await connection.execute(
                sqlalchemy.insert(User).values(
                    uuid=uuid,
                    user=email,
                    normalized_email=email,
                    password='x',
                    account_type=account_type,
                    space_refresh_token='refresh' if account_type == 'space' else None,
                )
            )
        for index, (account, role) in enumerate(((OWNER, 'owner'), (ADMIN, 'admin'), (VIEWER, 'viewer'))):
            await connection.execute(
                sqlalchemy.insert(WorkspaceMembership).values(
                    uuid=f'00000000-0000-0000-0000-0000000000c{index}',
                    workspace_uuid=WS,
                    account_uuid=account,
                    role=role,
                    status='active',
                    source='local',
                )
            )
        await connection.execute(
            sqlalchemy.insert(Webhook).values(id=7, workspace_uuid=WS, name='ops', url='https://hooks.example/x')
        )

    email = _Email()
    space = _Space()
    pusher = _Pusher()
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(data={'alerts': {'enabled': True}, 'api': {}}),
        persistence_mgr=_Persistence(engine),
        email_service=email,
        space_service=space,
        webhook_pusher=pusher,
        workspace_service=SimpleNamespace(get_workspace=_workspace),
        logger=SimpleNamespace(warning=lambda *a, **k: None),
    )
    service = AlertService(ap)
    service._queue = asyncio.Queue()
    # Alerts are opt-in; most tests exercise an enabled Workspace.
    await service.update_settings(WS, {'enabled': True})
    usage._workspaces.clear()
    yield SimpleNamespace(service=service, email=email, space=space, pusher=pusher, engine=engine)
    usage._workspaces.clear()
    await engine.dispose()


async def _workspace(workspace_uuid):
    return SimpleNamespace(name='Support Team')


async def _drain(service: AlertService) -> None:
    while not service._queue.empty():
        await service._handle_signal(service._queue.get_nowait())


async def _incidents(engine):
    async with engine.connect() as connection:
        return (await connection.execute(sqlalchemy.select(alert_entity.AlertIncident))).all()


async def test_threshold_opens_one_incident_and_notifies_once(env):
    service = env.service
    for _ in range(4):
        service.observe_failure(WS, 'pipeline_failures', 'pipe-1', 'Default', error_type='E', error_message='boom')
    await _drain(service)
    assert await _incidents(env.engine) == []

    service.observe_failure(
        WS,
        'pipeline_failures',
        'pipe-1',
        'Default',
        error_type='RuntimeError',
        error_message='upstream failed api_key=sk-abcdefghijklmnop user@example.com',
    )
    await _drain(service)
    incidents = await _incidents(env.engine)
    assert len(incidents) == 1
    assert incidents[0].state == 'firing'
    assert 'sk-abcdefghijklmnop' not in incidents[0].error_summary
    assert 'user@example.com' not in incidents[0].error_summary

    await service.tick()
    # Owner + admin receive it; the viewer does not.
    assert sorted(item['to'][0] for item in env.email.sent) == ['admin@example.com', 'owner@example.com']
    assert 'Support Team' in env.email.sent[0]['subject']
    assert 'sk-abcdefghijklmnop' not in env.email.sent[0]['text']

    # More failures and more passes do not notify again.
    for _ in range(10):
        service.observe_failure(WS, 'pipeline_failures', 'pipe-1', 'Default')
    await _drain(service)
    await service.tick()
    assert len(env.email.sent) == 2
    assert len(await _incidents(env.engine)) == 1


async def test_reminder_backoff_and_quiet_auto_resolve(env):
    service = env.service
    for _ in range(5):
        service.observe_failure(WS, 'pipeline_failures', 'pipe-1', 'Default')
    await _drain(service)
    await service.tick()
    assert len(env.email.sent) == 2

    old = alert_module.utcnow() - datetime.timedelta(hours=7)
    async with env.engine.begin() as connection:
        await connection.execute(sqlalchemy.update(alert_entity.AlertIncident).values(last_notified_at=old))
    await service.tick()
    assert len(env.email.sent) == 4
    assert '[LangBot] Still failing' in env.email.sent[-1]['subject']
    await service.tick()
    assert len(env.email.sent) == 4  # next reminder waits 12h

    quiet = alert_module.utcnow() - datetime.timedelta(minutes=16)
    async with env.engine.begin() as connection:
        await connection.execute(sqlalchemy.update(alert_entity.AlertIncident).values(last_seen_at=quiet))
    await service.tick()
    assert [incident.state for incident in await _incidents(env.engine)] == ['resolved']
    assert '[LangBot] Resolved' in env.email.sent[-1]['subject']
    sent = len(env.email.sent)
    await service.tick()
    assert len(env.email.sent) == sent
    assert WS not in service._active_workspaces


async def test_bot_offline_fires_on_one_crash_and_resolves_on_restart(env):
    service = env.service
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'QQ Bot', error_type='ConnectionError', error_message='x')
    await _drain(service)
    await service.tick()
    assert len(env.email.sent) == 2
    service.observe_recovery(WS, 'bot_offline', 'bot-1')
    await _drain(service)
    await service.tick()
    assert [incident.state for incident in await _incidents(env.engine)] == ['resolved']
    assert '[LangBot] Resolved' in env.email.sent[-1]['subject']


async def test_incident_resolved_before_first_notice_stays_silent(env, monkeypatch):
    monkeypatch.setattr(alert_module, 'FIRED_GRACE_SECONDS', 3600)
    service = env.service
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'QQ Bot')
    await _drain(service)
    await service.tick()
    service.observe_recovery(WS, 'bot_offline', 'bot-1')
    await _drain(service)
    await service.tick()
    assert env.email.sent == []


async def test_space_channel_never_sends_recipients_or_free_text(env):
    service = env.service
    env.email.enabled = False
    await service.update_settings(WS, {'enabled': True, 'email_channel': 'auto', 'webhook_ids': [7]})
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'QQ Bot', error_message='x' * 1000)
    await _drain(service)
    await service.tick()

    # Only the Space-linked admin is mailed, through their own token.
    assert len(env.space.calls) == 1
    token, payload = env.space.calls[0]
    assert token == 'token-for-admin@example.com'
    assert set(payload) == {
        'instance_id',
        'workspace_uuid',
        'workspace_name',
        'kind',
        'language',
        'incidents',
        'idempotency_key',
    }
    assert 'admin@example.com' not in str(payload)
    assert len(payload['incidents'][0]['error_summary']) <= 300
    assert env.email.sent == []
    # The selected webhook receives the structured event.
    assert env.pusher.events[0][1]['event_type'] == 'alert.fired'

    deliveries = await service.list_deliveries(WS)
    assert {(item['channel'], item['status']) for item in deliveries} == {('space', 'sent'), ('webhook', 'sent')}


async def test_space_quota_is_recorded_as_rate_limited(env):
    service = env.service
    env.email.enabled = False
    env.space.status = 429
    deliveries = await service.send_test(WS)
    assert [item['status'] for item in deliveries] == ['rate_limited']


async def test_settings_validation_mute_and_channel_choice(env):
    service = env.service
    with pytest.raises(ValueError):
        service.validate_settings({'email_channel': 'carrier-pigeon'})
    with pytest.raises(ValueError):
        service.validate_settings({'extra_recipients': ['not-an-email']})
    with pytest.raises(ValueError):
        service.validate_settings({'extra_recipients': [f'a{i}@example.com' for i in range(11)]})

    settings = await service.update_settings(
        WS,
        {
            'enabled': True,
            'email_channel': 'instance',
            'muted_account_uuids': [ADMIN],
            'extra_recipients': ['Oncall@Example.com'],
            'rules': {'pipeline_failures': {'threshold': 1, 'window_minutes': 999}, 'unknown': {}},
        },
    )
    # Thresholds and windows are clamped to the rule bounds.
    assert settings['rules']['pipeline_failures'] == {'enabled': True, 'threshold': 3, 'window_minutes': 60}
    assert 'unknown' not in settings['rules']

    await service.send_test(WS)
    assert sorted(item['to'][0] for item in env.email.sent) == ['oncall@example.com', 'owner@example.com']

    # Both channels available: the explicit choice decides.
    await service.update_settings(WS, {'enabled': True, 'email_channel': 'space'})
    await service.send_test(WS)
    assert len(env.space.calls) == 1
    await service.send_test(WS)  # third test within ten minutes is still allowed
    with pytest.raises(PermissionError):
        await service.send_test(WS)


async def test_daily_email_budget_caps_instance_mail(env, monkeypatch):
    monkeypatch.setattr(alert_module, 'MAX_EMAILS_PER_WORKSPACE_PER_DAY', 3)
    monkeypatch.setattr(alert_module, 'TEST_LIMIT', 10)
    service = env.service
    await service.send_test(WS)
    deliveries = await service.send_test(WS)
    assert [item['status'] for item in deliveries] == ['sent', 'rate_limited']


async def test_disabled_rule_and_instance_switch_ignore_failures(env):
    service = env.service
    await service.update_settings(WS, {'enabled': True, 'rules': {'model_failures': {'enabled': False}}})
    for _ in range(20):
        service.observe_failure(WS, 'model_failures', 'gpt', 'gpt')
    await _drain(service)
    assert await _incidents(env.engine) == []

    service.ap.instance_config.data['alerts']['enabled'] = False
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'Bot')
    assert service._queue.empty()


async def test_alerts_are_off_until_a_workspace_opts_in(env):
    service = env.service
    async with env.engine.begin() as connection:
        await connection.execute(sqlalchemy.delete(alert_entity.AlertSetting))
    service._settings_cache.clear()

    summary = await service.summary(WS)
    assert summary == {'enabled_instance_wide': True, 'enabled': False, 'firing': 0}
    for _ in range(10):
        service.observe_failure(WS, 'bot_offline', 'bot-1', 'Bot')
    await _drain(service)
    assert await _incidents(env.engine) == []

    # Saving settings without an explicit flag keeps alerts off.
    assert (await service.update_settings(WS, {'email_channel': 'auto'}))['enabled'] is False
    await service.update_settings(WS, {'enabled': True})
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'Bot')
    await _drain(service)
    assert (await service.summary(WS))['firing'] == 1
    state = await service.channel_state(WS)
    assert state['space']['supported'] is True


async def test_cloud_workspaces_are_opt_in_too(env):
    service = env.service
    async with env.engine.begin() as connection:
        await connection.execute(sqlalchemy.delete(alert_entity.AlertSetting))
    service._settings_cache.clear()
    service.ap.deployment = SimpleNamespace(mode='cloud')

    assert (await service.summary(WS))['enabled'] is False
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'Bot')
    await _drain(service)
    assert (await service.summary(WS))['firing'] == 0

    # An admin can still turn them on explicitly.
    await service.update_settings(WS, {'enabled': True})
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'Bot')
    await _drain(service)
    assert (await service.summary(WS))['firing'] == 1


def _usage_entries(metric):
    batch = usage.take_batch(WS)
    return [entry for entry in batch['c'] if entry[0] == metric] if batch else []


async def test_usage_incident_open_touch_and_resolve(env):
    service = env.service
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'Bot')
    await _drain(service)
    service._firing.clear()
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'Bot')
    await _drain(service)
    assert _usage_entries('alert.incident') == [['alert.incident', {'rule': 'bot_offline', 'event': 'opened'}, 1]]
    incident = (await _incidents(env.engine))[0]
    await service._resolve(WS, incident.fingerprint)
    await service._resolve(WS, incident.fingerprint)
    assert _usage_entries('alert.incident')[-1] == ['alert.incident', {'rule': 'bot_offline', 'event': 'resolved'}, 1]


async def test_usage_integrity_error_does_not_count(env, monkeypatch):
    service = env.service
    execute = service._execute

    async def conflict(workspace_uuid, statement):
        if isinstance(statement, sqlalchemy.sql.dml.Insert):
            raise sqlalchemy.exc.IntegrityError('insert', {}, Exception('duplicate'))
        return await execute(workspace_uuid, statement)

    monkeypatch.setattr(service, '_execute', conflict)
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'Bot')
    await _drain(service)
    assert _usage_entries('alert.incident') == []


async def test_usage_concurrent_resolve_does_not_count_zero_rows(env, monkeypatch):
    service = env.service
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'Bot')
    await _drain(service)
    incident = (await _incidents(env.engine))[0]
    usage._workspaces.clear()
    execute = service._execute

    async def competing_update(workspace_uuid, statement):
        if isinstance(statement, sqlalchemy.sql.dml.Update):
            await execute(workspace_uuid, statement)
        return await execute(workspace_uuid, statement)

    monkeypatch.setattr(service, '_execute', competing_update)
    await service._resolve(WS, incident.fingerprint)
    assert _usage_entries('alert.incident') == []


async def test_usage_quiet_resolve_counts_each_rule_rowcount(env):
    service = env.service
    for rule in ('pipeline_failures', 'model_failures'):
        for subject in ('one', 'two', 'three'):
            for _ in range(10):
                service.observe_failure(WS, rule, subject, subject)
    await _drain(service)
    assert len(await _incidents(env.engine)) == 6
    usage._workspaces.clear()
    async with env.engine.begin() as connection:
        await connection.execute(
            sqlalchemy.update(alert_entity.AlertIncident).values(
                last_seen_at=alert_module.utcnow() - datetime.timedelta(days=1)
            )
        )
    await service._tick_workspace(WS)
    await service._tick_workspace(WS)
    assert _usage_entries('alert.incident') == [
        ['alert.incident', {'rule': 'pipeline_failures', 'event': 'resolved'}, 3],
        ['alert.incident', {'rule': 'model_failures', 'event': 'resolved'}, 3],
    ]


@pytest.mark.parametrize('channel', ['instance', 'space', 'off'])
@pytest.mark.parametrize('outcome', ['ok', 'failed', 'rate_limited'])
async def test_usage_delivery_rows_and_test_notifications(env, monkeypatch, channel, outcome):
    service = env.service
    await service.update_settings(WS, {'enabled': True, 'email_channel': channel, 'webhook_ids': [7]})
    if outcome == 'failed':
        monkeypatch.setattr(
            env.email, 'send', AsyncMock(return_value=EmailSendResult(status='failed', provider='smtp', error='test'))
        )
        env.space.status = 500
        monkeypatch.setattr(env.pusher, 'deliver_event', AsyncMock(return_value=[False]))
    elif outcome == 'rate_limited':
        monkeypatch.setattr(service, '_email_budget', AsyncMock(return_value=0))
        env.space.status = 429
    for notice in ('test', 'fired', 'reminder', 'resolved'):
        usage._workspaces.clear()
        deliveries = await service.send_test(WS) if notice == 'test' else await service.dispatch(WS, notice, [])
        expected = {}
        for delivery in deliveries:
            status = 'ok' if delivery['status'] == 'sent' else delivery['status']
            key = (delivery['channel'], status)
            expected[key] = expected.get(key, 0) + 1
        assert expected[('webhook', 'failed' if outcome == 'failed' else 'ok')] == 1
        if channel != 'off':
            assert expected[('email' if channel == 'instance' else 'space', outcome)] > 0
        actual = {(entry[1]['via'], entry[1]['outcome']): entry[2] for entry in _usage_entries('alert.delivery')}
        assert actual == expected
        assert all(entry[1]['notice'] == notice for entry in _usage_entries('alert.delivery'))


async def test_usage_settings_saved_values_and_opt_out(env):
    service = env.service
    service.ap.instance_config.data['alerts']['enabled'] = False
    await service.update_settings(WS, {'enabled': True, 'email_channel': 'space'})
    assert _usage_entries('alert.settings.update') == [
        ['alert.settings.update', {'enabled': 'yes', 'channel': 'space'}, 1]
    ]
    with pytest.raises(ValueError):
        await service.update_settings(WS, {'email_channel': 'invalid'})
    assert _usage_entries('alert.settings.update')[0][2] == 1
    usage._workspaces.clear()
    service.ap.instance_config.data['space'] = {'disable_telemetry': True}
    await service.update_settings(WS, {'enabled': True})
    service.ap.instance_config.data['alerts']['enabled'] = True
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'Bot')
    await _drain(service)
    await service.tick()
    incident = (await _incidents(env.engine))[0]
    await service._resolve(WS, incident.fingerprint)
    await service.send_test(WS)
    assert usage.take_batch(WS) is None


async def test_usage_database_events_reach_workspace_heartbeat(env):
    service = env.service
    service.ap.alert_service = service
    await service.update_settings(WS, {'enabled': True, 'email_channel': 'instance'})
    service.observe_failure(WS, 'bot_offline', 'bot-1', 'Bot')
    await _drain(service)
    await service.tick()
    app = Application()
    app.instance_config = service.ap.instance_config
    app.persistence_mgr = service.ap.persistence_mgr
    app.alert_service = service
    app.workspace_service = SimpleNamespace(
        list_active_execution_bindings=AsyncMock(return_value=[SimpleNamespace(workspace_uuid=WS)])
    )
    (payload,) = await heartbeat.build_heartbeat_payloads(app.heartbeat_source())
    batch = payload['features']['usage']
    assert batch['v'] == 1
    assert batch['c'] == [
        ['alert.settings.update', {'enabled': 'yes', 'channel': 'instance'}, 1],
        ['alert.incident', {'rule': 'bot_offline', 'event': 'opened'}, 1],
        ['alert.delivery', {'notice': 'fired', 'via': 'email', 'outcome': 'ok'}, 2],
        ['alert.state', {'enabled': 'yes', 'channel': 'instance'}, 1],
    ]
    assert usage.take_batch('another-workspace') is None
    usage.ack(WS, batch)
    assert usage.take_batch(WS) is None


async def test_workflow_and_agent_failures_open_named_incidents(env):
    from langbot.pkg.entity.persistence.agent import Agent
    from langbot.pkg.entity.persistence.workflow import Workflow

    async with env.engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(sync, tables=[Agent.__table__, Workflow.__table__])
        )
        await connection.execute(
            sqlalchemy.insert(Workflow).values(uuid='wf-1', workspace_uuid=WS, name='Sign in', graph={})
        )
    service = env.service
    for _ in range(3):
        service.observe_failure(WS, 'workflow_failures', 'wf-1', error_type='workflow_run_failed', error_message='x')
    for _ in range(4):
        service.observe_failure(WS, 'agent_failures', 'agent-1', error_type='agent_run_failed')
    await _drain(service)
    incidents = {item.rule: item for item in await _incidents(env.engine)}
    # Workflows alert at 3 failures by default, Agents at 5.
    assert set(incidents) == {'workflow_failures'}
    assert incidents['workflow_failures'].subject_name == 'Sign in'
    service.observe_failure(WS, 'agent_failures', 'agent-1', error_type='agent_run_failed')
    await _drain(service)
    incidents = {item.rule: item for item in await _incidents(env.engine)}
    # An Agent that no longer exists keeps its id as the name.
    assert incidents['agent_failures'].subject_name == 'agent-1'
