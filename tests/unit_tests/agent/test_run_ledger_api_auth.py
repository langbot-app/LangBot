"""Tests for Runner run ledger pull API authorization."""

from __future__ import annotations

import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker

from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.agent.runner.session_registry import AgentRunSessionRegistry
from langbot.pkg.entity.persistence import agent_run as agent_run_model
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.plugin.handler import RuntimeConnectionHandler
from langbot.pkg.storage.media import MediaCache
from langbot_plugin.api.entities.builtin.runner.run_ledger import (
    AgentRun,
    AgentRunEvent,
    RunEventPage,
    RunPage,
)
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction

from .conftest import bind_runtime_action_context, make_resources

pytestmark = pytest.mark.usefixtures('installed_legacy_plugin')


class FakeConnection:
    pass


class FakeApplication:
    def __init__(self, db_engine, admin_plugins=None, runner_registry=None):
        self.logger = MagicMock()
        self.persistence_mgr = MagicMock()
        self.persistence_mgr.get_db_engine = MagicMock(return_value=db_engine)
        self.runner_registry = runner_registry
        self.instance_config = SimpleNamespace(
            data={
                'runner': {
                    'admin_plugins': admin_plugins or [],
                }
            }
        )


@pytest.fixture
def session_registry(monkeypatch):
    registry = AgentRunSessionRegistry()
    monkeypatch.setattr(
        'langbot.pkg.agent.runner.session_registry._global_registry',
        registry,
    )
    return registry


@pytest.fixture
async def db_engine():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    assert agent_run_model.AgentRun.__tablename__ == 'agent_run'
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


class FakeRunnerRegistry:
    def __init__(self, runners):
        self.runners = runners
        self.calls = []

    async def list_runners(self, context, *, bound_plugins=None, use_cache=True):
        self.calls.append(
            {
                'workspace_uuid': context.workspace_uuid,
                'bound_plugins': bound_plugins,
                'use_cache': use_cache,
            }
        )
        return self.runners


def _handler(
    db_engine,
    admin_plugins=None,
    runner_registry=None,
    plugin_identity='test/runner',
):
    async def fake_disconnect():
        return True

    fake_app = FakeApplication(db_engine, admin_plugins=admin_plugins, runner_registry=runner_registry)
    return bind_runtime_action_context(
        RuntimeConnectionHandler(FakeConnection(), fake_disconnect, fake_app),
        fake_app,
        plugin_identity=plugin_identity,
    )


async def _register_session(
    session_registry,
    *,
    run_id='run_1',
    conversation_id='conv_1',
    available_apis=None,
):
    await session_registry.register(
        run_id=run_id,
        runner_id='plugin:test/runner/default',
        query_id=None,
        plugin_identity='test/runner',
        resources=make_resources(),
        conversation_id=conversation_id,
        bot_id='bot_1',
        workspace_id='workspace-test',
        thread_id=None,
        available_apis=available_apis or {},
    )


async def _create_run(
    db_engine,
    *,
    run_id='run_1',
    conversation_id='conv_1',
    bot_id='bot_1',
    workspace_id='workspace-test',
    thread_id=None,
    plugin_identity='test/runner',
    runner_id='plugin:test/runner/default',
    available_apis=None,
    status='running',
    queue_name=None,
    priority=0,
    requested_runtime_id=None,
):
    store = RunLedgerStore(db_engine)
    await store.create_run(
        run_id=run_id,
        event_id='evt_1',
        binding_id='binding_1',
        runner_id=runner_id,
        conversation_id=conversation_id,
        bot_id=bot_id,
        workspace_id=workspace_id,
        thread_id=thread_id,
        status=status,
        queue_name=queue_name,
        priority=priority,
        requested_runtime_id=requested_runtime_id,
        authorization={
            'runner_id': runner_id,
            'binding_id': 'binding_1',
            'plugin_identity': plugin_identity,
            'resources': make_resources(),
            'available_apis': available_apis or {},
            'conversation_id': conversation_id,
            'bot_id': bot_id,
            'workspace_id': workspace_id,
            'thread_id': thread_id,
            'state_policy': {'enable_state': True, 'state_scopes': ['conversation', 'actor']},
            'state_context': {},
        },
    )
    await store.append_event(
        run_id=run_id,
        sequence=1,
        event_type='message.completed',
        data={'message': {'role': 'assistant', 'content': 'ok'}},
    )


@pytest.fixture
async def ledger_snapshot(db_engine):
    await _create_run(
        db_engine, run_id='workspace_guard', workspace_id='workspace_guard', plugin_identity='guard/runner'
    )

    async def snapshot():
        async with AsyncSession(db_engine) as session:
            return [
                (await session.execute(sqlalchemy.select(*model.__table__.c).order_by(model.id))).mappings().all()
                for model in (agent_run_model.AgentRun, agent_run_model.AgentRunEvent)
            ]

    return snapshot


@pytest.mark.asyncio
async def test_run_get_returns_current_run(session_registry, db_engine):
    await _register_session(session_registry, available_apis={'run_get': True})
    await _create_run(db_engine)
    handler = _handler(db_engine)
    run_get = handler.actions[PluginToRuntimeAction.RUN_GET.value]

    result = await run_get(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert result.code == 0
    run = AgentRun.model_validate(result.data)
    assert run.run_id == 'run_1'
    assert run.status == 'running'


@pytest.mark.asyncio
async def test_run_list_rejects_cross_conversation(session_registry, db_engine):
    await _register_session(session_registry, available_apis={'run_list': True})
    handler = _handler(db_engine)
    run_list = handler.actions[PluginToRuntimeAction.RUN_LIST.value]

    result = await run_list(
        {
            'run_id': 'run_1',
            'conversation_id': 'conv_other',
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert result.code != 0
    assert 'not accessible' in result.message.lower()


@pytest.mark.asyncio
async def test_run_list_returns_scoped_runs(session_registry, db_engine):
    await _register_session(session_registry, available_apis={'run_list': True})
    await _create_run(db_engine)
    await _create_run(db_engine, run_id='run_other', conversation_id='conv_other')
    handler = _handler(db_engine)
    run_list = handler.actions[PluginToRuntimeAction.RUN_LIST.value]

    result = await run_list(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert result.code == 0
    page = RunPage.model_validate(result.data)
    assert [run.run_id for run in page.items] == ['run_1']


@pytest.mark.asyncio
async def test_run_list_filters_same_scope_different_runner_owner(session_registry, db_engine):
    await _register_session(session_registry, available_apis={'run_list': True})
    await _create_run(db_engine)
    await _create_run(
        db_engine,
        run_id='run_other_owner',
        conversation_id='conv_1',
        plugin_identity='other/runner',
        runner_id='plugin:other/runner/default',
        available_apis={'run_list': True},
    )
    handler = _handler(db_engine)
    run_list = handler.actions[PluginToRuntimeAction.RUN_LIST.value]

    result = await run_list(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert result.code == 0
    page = RunPage.model_validate(result.data)
    assert [run.run_id for run in page.items] == ['run_1']


@pytest.mark.asyncio
async def test_non_admin_target_run_actions_reject_same_scope_different_runner_owner(
    session_registry,
    db_engine,
    ledger_snapshot,
):
    await _register_session(
        session_registry,
        available_apis={
            'run_get': True,
            'run_events_page': True,
            'run_cancel': True,
            'run_append_result': True,
            'run_finalize': True,
        },
    )
    await _create_run(
        db_engine,
        available_apis={
            'run_get': True,
            'run_events_page': True,
            'run_cancel': True,
            'run_append_result': True,
            'run_finalize': True,
        },
    )
    await _create_run(
        db_engine,
        run_id='run_other_owner',
        conversation_id='conv_1',
        plugin_identity='other/runner',
        runner_id='plugin:other/runner/default',
        available_apis={
            'run_get': True,
            'run_events_page': True,
            'run_cancel': True,
            'run_append_result': True,
            'run_finalize': True,
        },
    )
    handler = _handler(db_engine)

    calls = [
        (
            PluginToRuntimeAction.RUN_GET.value,
            {
                'run_id': 'run_1',
                'target_run_id': 'run_other_owner',
                'caller_plugin_identity': 'test/runner',
            },
        ),
        (
            PluginToRuntimeAction.RUN_EVENTS_PAGE.value,
            {
                'run_id': 'run_1',
                'target_run_id': 'run_other_owner',
                'caller_plugin_identity': 'test/runner',
            },
        ),
        (
            PluginToRuntimeAction.RUN_CANCEL.value,
            {
                'run_id': 'run_1',
                'target_run_id': 'run_other_owner',
                'caller_plugin_identity': 'test/runner',
                'reason': 'not allowed',
            },
        ),
        (
            PluginToRuntimeAction.RUN_APPEND_RESULT.value,
            {
                'run_id': 'run_1',
                'target_run_id': 'run_other_owner',
                'caller_plugin_identity': 'test/runner',
                'sequence': 2,
                'result': {
                    'type': 'tool.call.started',
                    'data': {'tool_call_id': 'call_1', 'tool_name': 'weather'},
                },
            },
        ),
        (
            PluginToRuntimeAction.RUN_FINALIZE.value,
            {
                'run_id': 'run_1',
                'target_run_id': 'run_other_owner',
                'caller_plugin_identity': 'test/runner',
                'status': 'completed',
            },
        ),
    ]

    before = await ledger_snapshot()
    for action, payload in calls:
        result = await handler.actions[action](payload)
        assert result.code != 0, action
        assert 'not accessible' in result.message.lower()
        assert await ledger_snapshot() == before


@pytest.mark.asyncio
async def test_run_events_page_returns_events(session_registry, db_engine):
    await _register_session(session_registry, available_apis={'run_events_page': True})
    await _create_run(db_engine)
    handler = _handler(db_engine)
    run_events_page = handler.actions[PluginToRuntimeAction.RUN_EVENTS_PAGE.value]

    result = await run_events_page(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert result.code == 0
    page = RunEventPage.model_validate(result.data)
    assert [item.sequence for item in page.items] == [1]
    assert page.items[0].type == 'message.completed'


@pytest.mark.asyncio
async def test_run_get_uses_persistent_authorization_after_session_expired(db_engine):
    await _create_run(db_engine, available_apis={'run_get': True})
    handler = _handler(db_engine)
    run_get = handler.actions[PluginToRuntimeAction.RUN_GET.value]

    result = await run_get(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert result.code == 0
    run = AgentRun.model_validate(result.data)
    assert run.run_id == 'run_1'


@pytest.mark.asyncio
async def test_persistent_run_get_rejects_cross_scope(db_engine):
    await _create_run(db_engine, available_apis={'run_get': True})
    await _create_run(
        db_engine,
        run_id='run_other',
        conversation_id='conv_other',
        available_apis={'run_get': True},
    )
    handler = _handler(db_engine)
    run_get = handler.actions[PluginToRuntimeAction.RUN_GET.value]

    result = await run_get(
        {
            'run_id': 'run_1',
            'target_run_id': 'run_other',
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert result.code != 0
    assert 'not accessible' in result.message.lower()


@pytest.mark.asyncio
async def test_persistent_run_get_requires_capability(db_engine):
    await _create_run(db_engine, available_apis={'run_get': False})
    handler = _handler(db_engine)
    run_get = handler.actions[PluginToRuntimeAction.RUN_GET.value]

    result = await run_get(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert result.code != 0
    assert 'not authorized' in result.message.lower()


@pytest.mark.asyncio
async def test_agent_run_admin_can_list_all_runs_with_own_run_session(session_registry, db_engine):
    await _register_session(session_registry, available_apis={})
    await _create_run(db_engine)
    await _create_run(
        db_engine,
        run_id='run_other',
        conversation_id='conv_other',
        bot_id='bot_other',
        workspace_id='workspace_other',
        plugin_identity='other/runner',
        runner_id='plugin:other/runner/default',
        available_apis={'run_list': True},
    )
    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'test/runner',
                'permissions': ['agent_run:admin'],
            }
        ],
    )
    run_list = handler.actions[PluginToRuntimeAction.RUN_LIST.value]

    result = await run_list(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'statuses': ['running'],
        }
    )

    assert result.code == 0
    page = RunPage.model_validate(result.data)
    assert [run.run_id for run in page.items] == ['run_other', 'run_1']


@pytest.mark.asyncio
async def test_agent_run_admin_permission_string_allows_without_run_id(db_engine):
    await _create_run(db_engine)
    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'test/runner',
                'permissions': 'agent_run:admin',
            }
        ],
    )
    run_list = handler.actions[PluginToRuntimeAction.RUN_LIST.value]

    result = await run_list(
        {
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert result.code == 0
    page = RunPage.model_validate(result.data)
    assert [run.run_id for run in page.items] == ['run_1']


@pytest.mark.asyncio
async def test_agent_run_admin_can_list_runner_registry_without_run_id(db_engine):
    runner_registry = FakeRunnerRegistry(
        [
            {
                'id': 'plugin:test/runner/default',
                'source': 'plugin',
                'plugin_author': 'test',
                'plugin_name': 'runner',
                'runner_name': 'default',
                'label': {'en_US': 'Default'},
            }
        ]
    )
    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'langbot/control',
                'permissions': ['agent_run:admin'],
            }
        ],
        runner_registry=runner_registry,
        plugin_identity='langbot/control',
    )
    runner_list = handler.actions['runner_list']

    result = await runner_list(
        {
            'caller_plugin_identity': 'langbot/control',
            'include_plugins': ['test/runner'],
        }
    )

    assert result.code == 0
    assert result.data['items'][0]['id'] == 'plugin:test/runner/default'
    assert runner_registry.calls == [
        {
            'workspace_uuid': 'workspace-test',
            'bound_plugins': ['test/runner'],
            'use_cache': True,
        }
    ]


@pytest.mark.asyncio
async def test_unconfigured_plugin_cannot_list_runner_registry(db_engine):
    handler = _handler(db_engine, runner_registry=FakeRunnerRegistry([]))
    runner_list = handler.actions['runner_list']

    result = await runner_list({'caller_plugin_identity': 'test/runner'})

    assert result.code != 0
    assert 'not authorized' in result.message.lower()


@pytest.mark.asyncio
async def test_agent_run_admin_can_get_and_page_cross_scope_with_own_run_session(session_registry, db_engine):
    await _register_session(session_registry, available_apis={})
    await _create_run(
        db_engine,
        run_id='run_other',
        conversation_id='conv_other',
        bot_id='bot_other',
        workspace_id='workspace_other',
        plugin_identity='other/runner',
        runner_id='plugin:other/runner/default',
        available_apis={'run_get': True, 'run_events_page': True},
    )
    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'test/runner',
                'permissions': ['agent_run:admin'],
            }
        ],
    )
    run_get = handler.actions[PluginToRuntimeAction.RUN_GET.value]
    run_events_page = handler.actions[PluginToRuntimeAction.RUN_EVENTS_PAGE.value]

    run_result = await run_get(
        {
            'run_id': 'run_1',
            'target_run_id': 'run_other',
            'caller_plugin_identity': 'test/runner',
        }
    )
    events_result = await run_events_page(
        {
            'run_id': 'run_1',
            'target_run_id': 'run_other',
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert run_result.code == 0
    assert AgentRun.model_validate(run_result.data).run_id == 'run_other'
    assert events_result.code == 0
    page = RunEventPage.model_validate(events_result.data)
    assert [event.type for event in page.items] == ['message.completed']


@pytest.mark.asyncio
async def test_agent_run_admin_can_get_and_page_cross_scope_without_run_id(db_engine):
    await _create_run(
        db_engine,
        run_id='run_other',
        conversation_id='conv_other',
        bot_id='bot_other',
        workspace_id='workspace_other',
        plugin_identity='other/runner',
        runner_id='plugin:other/runner/default',
    )
    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'langbot/control',
                'permissions': ['agent_run:admin'],
            }
        ],
        plugin_identity='langbot/control',
    )
    run_get = handler.actions[PluginToRuntimeAction.RUN_GET.value]
    run_events_page = handler.actions[PluginToRuntimeAction.RUN_EVENTS_PAGE.value]

    run_result = await run_get(
        {
            'target_run_id': 'run_other',
            'caller_plugin_identity': 'langbot/control',
        }
    )
    events_result = await run_events_page(
        {
            'target_run_id': 'run_other',
            'caller_plugin_identity': 'langbot/control',
        }
    )

    assert run_result.code == 0
    assert AgentRun.model_validate(run_result.data).run_id == 'run_other'
    assert events_result.code == 0
    page = RunEventPage.model_validate(events_result.data)
    assert [event.type for event in page.items] == ['message.completed']


@pytest.mark.asyncio
async def test_unconfigured_plugin_cannot_use_admin_run_actions_without_run_id(db_engine):
    await _create_run(db_engine)
    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'langbot/control',
                'permissions': ['agent_run:admin'],
            }
        ],
    )
    run_list = handler.actions[PluginToRuntimeAction.RUN_LIST.value]

    result = await run_list(
        {
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert result.code != 0
    assert 'run_id is required' in result.message.lower()


@pytest.mark.asyncio
async def test_agent_run_admin_can_cancel_cross_scope_with_own_run_session(session_registry, db_engine):
    await _register_session(session_registry, available_apis={})
    await _create_run(
        db_engine,
        run_id='run_other',
        conversation_id='conv_other',
        bot_id='bot_other',
        workspace_id='workspace_other',
        plugin_identity='other/runner',
        runner_id='plugin:other/runner/default',
    )
    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'test/runner',
                'permissions': ['agent_run:admin'],
            }
        ],
    )
    run_cancel = handler.actions[PluginToRuntimeAction.RUN_CANCEL.value]

    result = await run_cancel(
        {
            'run_id': 'run_1',
            'target_run_id': 'run_other',
            'caller_plugin_identity': 'test/runner',
            'reason': 'admin requested',
        }
    )

    assert result.code == 0
    run = AgentRun.model_validate(result.data)
    assert run.run_id == 'run_other'
    assert run.cancel_requested_at is not None
    assert run.status_reason == 'admin requested'
    events, _next_cursor, _prev_cursor, _has_more = await RunLedgerStore(db_engine).page_run_events(
        run_id='run_other',
    )
    assert [event['type'] for event in events] == ['message.completed', 'admin.run_cancel']
    assert events[1]['source'] == 'host'
    assert events[1]['data']['caller_plugin_identity'] == 'test/runner'
    assert events[1]['metadata'] == {'permission': 'agent_run:admin'}


@pytest.mark.asyncio
async def test_configured_admin_identity_cannot_be_spoofed_with_other_run_session(session_registry, db_engine):
    await _register_session(session_registry, available_apis={})
    await _create_run(db_engine)
    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'langbot/control',
                'permissions': ['agent_run:admin'],
            }
        ],
    )
    run_get = handler.actions[PluginToRuntimeAction.RUN_GET.value]

    result = await run_get(
        {
            'run_id': 'run_1',
            'target_run_id': 'run_1',
            'caller_plugin_identity': 'langbot/control',
        }
    )

    assert result.code != 0
    assert 'does not match' in result.message.lower()


@pytest.mark.asyncio
async def test_agent_run_admin_permission_does_not_grant_runtime_admin(session_registry, db_engine):
    await _register_session(session_registry, available_apis={})
    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'test/runner',
                'permissions': ['agent_run:admin'],
            }
        ],
    )
    runtime_list = handler.actions[PluginToRuntimeAction.RUNTIME_LIST.value]

    result = await runtime_list(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert result.code != 0
    assert 'not authorized' in result.message.lower()


@pytest.mark.asyncio
async def test_runtime_admin_can_register_list_and_claim_with_own_run_session(session_registry, db_engine):
    await _register_session(session_registry, available_apis={})
    await RunLedgerStore(db_engine).create_run(
        run_id='queued_run',
        event_id='evt_queued',
        binding_id='binding_1',
        runner_id='plugin:other/runner/default',
        conversation_id='conv_1',
        bot_id='bot_1',
        workspace_id='workspace-test',
        status='queued',
        queue_name='default',
        priority=5,
    )
    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'test/runner',
                'permissions': ['runtime:admin'],
            }
        ],
    )
    runtime_register = handler.actions[PluginToRuntimeAction.RUNTIME_REGISTER.value]
    runtime_list = handler.actions[PluginToRuntimeAction.RUNTIME_LIST.value]
    run_claim = handler.actions[PluginToRuntimeAction.RUN_CLAIM.value]

    registered = await runtime_register(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'display_name': 'Runtime 1',
            'labels': {'region': 'test'},
        }
    )
    page = await runtime_list(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'statuses': ['online'],
            'labels': {'region': 'test'},
        }
    )
    claimed = await run_claim(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'queue_name': 'default',
            'runner_ids': ['plugin:other/runner/default'],
        }
    )

    assert registered.code == 0
    assert registered.data['runtime_id'] == 'runtime_1'
    assert page.code == 0
    assert [item['runtime_id'] for item in page.data['items']] == ['runtime_1']
    assert claimed.code == 0
    assert claimed.data['run_id'] == 'queued_run'
    assert claimed.data['claimed_by_runtime_id'] == 'runtime_1'


@pytest.mark.asyncio
async def test_runtime_admin_can_register_list_and_claim_without_run_id(db_engine):
    await RunLedgerStore(db_engine).create_run(
        run_id='queued_run',
        event_id='evt_queued',
        binding_id='binding_1',
        runner_id='plugin:other/runner/default',
        conversation_id='conv_1',
        bot_id='bot_1',
        workspace_id='workspace-test',
        status='queued',
        queue_name='default',
        priority=5,
    )
    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'langbot/control',
                'permissions': ['runtime:admin'],
            }
        ],
        plugin_identity='langbot/control',
    )
    runtime_register = handler.actions[PluginToRuntimeAction.RUNTIME_REGISTER.value]
    runtime_list = handler.actions[PluginToRuntimeAction.RUNTIME_LIST.value]
    run_claim = handler.actions[PluginToRuntimeAction.RUN_CLAIM.value]

    registered = await runtime_register(
        {
            'caller_plugin_identity': 'langbot/control',
            'runtime_id': 'runtime_1',
            'display_name': 'Runtime 1',
            'labels': {'region': 'test'},
        }
    )
    page = await runtime_list(
        {
            'caller_plugin_identity': 'langbot/control',
            'statuses': ['online'],
            'labels': {'region': 'test'},
        }
    )
    claimed = await run_claim(
        {
            'caller_plugin_identity': 'langbot/control',
            'runtime_id': 'runtime_1',
            'queue_name': 'default',
            'runner_ids': ['plugin:other/runner/default'],
        }
    )

    assert registered.code == 0
    assert registered.data['runtime_id'] == 'runtime_1'
    assert page.code == 0
    assert [item['runtime_id'] for item in page.data['items']] == ['runtime_1']
    assert claimed.code == 0
    assert claimed.data['run_id'] == 'queued_run'
    assert claimed.data['claimed_by_runtime_id'] == 'runtime_1'


@pytest.mark.asyncio
async def test_runtime_admin_can_reconcile_without_run_id(db_engine):
    store = RunLedgerStore(db_engine)
    await store.register_runtime(
        runtime_id='runtime_stale',
        display_name='Runtime Stale',
        heartbeat_deadline_seconds=60,
    )
    await store.create_run(
        run_id='claimed_run',
        event_id='evt_claimed',
        binding_id='binding_1',
        runner_id='plugin:other/runner/default',
        status='queued',
        queue_name='default',
    )
    claim = await store.claim_next_run(runtime_id='runtime_stale', queue_name='default', lease_seconds=60)
    assert claim is not None

    session_factory = sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    expired_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)
    async with session_factory() as session:
        await session.execute(
            sqlalchemy.update(agent_run_model.AgentRun)
            .where(agent_run_model.AgentRun.run_id == 'claimed_run')
            .values(claim_lease_expires_at=expired_at)
        )
        await session.execute(
            sqlalchemy.update(agent_run_model.AgentRuntime)
            .where(agent_run_model.AgentRuntime.runtime_id == 'runtime_stale')
            .values(
                last_heartbeat_at=expired_at,
                heartbeat_deadline_at=expired_at,
            )
        )
        await session.commit()

    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'langbot/control',
                'permissions': ['runtime:admin'],
            }
        ],
        plugin_identity='langbot/control',
    )
    runtime_reconcile = handler.actions['runtime_reconcile']

    result = await runtime_reconcile({'caller_plugin_identity': 'langbot/control'})

    assert result.code == 0
    assert result.data['stale_count'] == 1
    assert result.data['released_claim_count'] == 1
    assert result.data['stale_runtimes'][0]['runtime_id'] == 'runtime_stale'
    assert result.data['released_claims'][0]['run_id'] == 'claimed_run'
    assert (await store.get_runtime('runtime_stale'))['status'] == 'stale'
    released_run = await store.get_run('claimed_run')
    assert released_run is not None
    assert released_run['status'] == 'queued'
    assert released_run['claimed_by_runtime_id'] is None
    assert 'claim_token' not in released_run


@pytest.mark.asyncio
async def test_unconfigured_plugin_cannot_reconcile_runtime(db_engine):
    handler = _handler(db_engine)
    runtime_reconcile = handler.actions['runtime_reconcile']

    result = await runtime_reconcile({'caller_plugin_identity': 'test/runner'})

    assert result.code != 0
    assert 'not authorized' in result.message.lower()


@pytest.mark.asyncio
async def test_disabled_admin_plugin_entry_does_not_grant_access(session_registry, db_engine):
    await _register_session(session_registry, available_apis={})
    await _create_run(db_engine)
    handler = _handler(
        db_engine,
        admin_plugins=[
            {
                'identity': 'test/runner',
                'permissions': ['agent_run:admin', 'runtime:admin'],
                'enabled': False,
            }
        ],
    )
    run_get = handler.actions[PluginToRuntimeAction.RUN_GET.value]

    result = await run_get(
        {
            'run_id': 'run_1',
            'target_run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
        }
    )

    assert result.code != 0
    assert 'not authorized' in result.message.lower()


@pytest.mark.asyncio
async def test_run_cancel_basic_path(session_registry, db_engine):
    await _register_session(session_registry, available_apis={'run_cancel': True})
    await _create_run(db_engine)
    handler = _handler(db_engine)
    run_cancel = handler.actions[PluginToRuntimeAction.RUN_CANCEL.value]

    result = await run_cancel(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'reason': 'user requested',
        }
    )

    assert result.code == 0
    run = AgentRun.model_validate(result.data)
    assert run.run_id == 'run_1'
    assert run.cancel_requested_at is not None
    assert run.status_reason == 'user requested'


@pytest.mark.asyncio
async def test_run_append_result_basic_path(session_registry, db_engine):
    await _register_session(session_registry, available_apis={'run_append_result': True})
    await _create_run(db_engine)
    handler = _handler(db_engine)
    run_append_result = handler.actions[PluginToRuntimeAction.RUN_APPEND_RESULT.value]

    result = await run_append_result(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'sequence': 2,
            'result': {
                'type': 'tool.call.started',
                'data': {'tool_call_id': 'call_1', 'tool_name': 'weather'},
                'usage': {'output_tokens': 1},
            },
        }
    )

    assert result.code == 0
    event = AgentRunEvent.model_validate(result.data)
    assert event.run_id == 'run_1'
    assert event.sequence == 2
    assert event.type == 'tool.call.started'
    assert event.data == {'tool_call_id': 'call_1', 'tool_name': 'weather'}
    assert event.usage == {'output_tokens': 1}


@pytest.mark.asyncio
async def test_run_append_result_uses_cas_and_redacts_metadata(session_registry, db_engine):
    await _register_session(session_registry, available_apis={'run_append_result': True})
    await _create_run(db_engine)
    handler = _handler(db_engine)
    objects = {}

    async def save(key, data):
        objects[key] = data

    storage = SimpleNamespace(
        storage_provider=SimpleNamespace(exists=AsyncMock(return_value=False), save=AsyncMock(side_effect=save))
    )
    storage.media_cache = MediaCache(handler.ap, storage)
    handler.ap.storage_mgr = storage
    image = {'type': 'Image', 'base64': 'eA=='}
    result = await handler.actions[PluginToRuntimeAction.RUN_APPEND_RESULT.value](
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'sequence': 2,
            'event_type': 'tool.call.completed',
            'data': {'tool_call_id': 'call_1', 'tool_name': 'image', 'result': {'images': [image]}},
            'metadata': {'preview': image},
        }
    )
    assert result.code == 0
    event = AgentRunEvent.model_validate(result.data)
    saved = event.data['result']['images'][0]
    assert saved['base64'] is None
    assert saved['url'].startswith('/api/v1/files/media/')
    assert objects == {saved['storage_key']: b'x'}
    async with db_engine.connect() as conn:
        metadata = (
            await conn.execute(
                sqlalchemy.select(agent_run_model.AgentRunEvent.metadata_json).where(
                    agent_run_model.AgentRunEvent.sequence == 2
                )
            )
        ).scalar_one()
    assert json.loads(metadata)['preview']['base64'] is None
    assert image['base64'] == 'eA=='


@pytest.mark.asyncio
async def test_run_append_result_rejects_side_effecting_result_type(session_registry, db_engine, ledger_snapshot):
    await _register_session(session_registry, available_apis={'run_append_result': True})
    await _create_run(db_engine)
    handler = _handler(db_engine)
    run_append_result = handler.actions[PluginToRuntimeAction.RUN_APPEND_RESULT.value]
    before = await ledger_snapshot()

    result = await run_append_result(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'sequence': 2,
            'result': {
                'type': 'message.completed',
                'data': {'message': {'role': 'assistant', 'content': 'hello'}},
            },
        }
    )

    assert result.code != 0
    assert 'canonical runner result path' in result.message
    assert await ledger_snapshot() == before


@pytest.mark.asyncio
async def test_run_append_result_rejects_unknown_result_type(session_registry, db_engine, ledger_snapshot):
    await _register_session(session_registry, available_apis={'run_append_result': True})
    await _create_run(db_engine)
    handler = _handler(db_engine)
    run_append_result = handler.actions[PluginToRuntimeAction.RUN_APPEND_RESULT.value]
    before = await ledger_snapshot()

    result = await run_append_result(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'sequence': 2,
            'result': {
                'type': 'unknown.event',
                'data': {},
            },
        }
    )

    assert result.code != 0
    assert 'unknown result type' in result.message
    assert await ledger_snapshot() == before


@pytest.mark.asyncio
async def test_run_append_result_validates_known_payloads(session_registry, db_engine, ledger_snapshot):
    await _register_session(session_registry, available_apis={'run_append_result': True})
    await _create_run(db_engine)
    handler = _handler(db_engine)
    run_append_result = handler.actions[PluginToRuntimeAction.RUN_APPEND_RESULT.value]
    before = await ledger_snapshot()

    result = await run_append_result(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'sequence': 2,
            'result': {
                'type': 'action.requested',
                'data': {'payload': {}},
            },
        }
    )

    assert result.code != 0
    assert 'invalid action.requested payload' in result.message
    assert await ledger_snapshot() == before


@pytest.mark.asyncio
async def test_run_append_and_finalize_claimed_target_require_active_claim(
    session_registry, db_engine, ledger_snapshot
):
    await _register_session(
        session_registry,
        available_apis={'run_append_result': True, 'run_finalize': True},
    )
    await _create_run(
        db_engine,
        available_apis={'run_append_result': True, 'run_finalize': True},
    )
    await _create_run(
        db_engine,
        run_id='run_claimed',
        conversation_id='conv_1',
        available_apis={'run_append_result': True, 'run_finalize': True},
        status='queued',
        queue_name='default',
    )
    store = RunLedgerStore(db_engine)
    claim = await store.claim_next_run(runtime_id='runtime_1', queue_name='default')
    assert claim is not None
    token = claim['claim_token']
    handler = _handler(db_engine)
    run_append_result = handler.actions[PluginToRuntimeAction.RUN_APPEND_RESULT.value]
    run_finalize = handler.actions[PluginToRuntimeAction.RUN_FINALIZE.value]
    before = await ledger_snapshot()

    missing_claim = await run_append_result(
        {
            'run_id': 'run_1',
            'target_run_id': 'run_claimed',
            'caller_plugin_identity': 'test/runner',
            'sequence': 2,
            'result': {
                'type': 'tool.call.started',
                'data': {'tool_call_id': 'call_1', 'tool_name': 'weather'},
            },
        }
    )
    assert missing_claim.code != 0
    assert 'active claim ownership' in missing_claim.message
    assert await ledger_snapshot() == before
    wrong_claim = await run_finalize(
        {
            'run_id': 'run_1',
            'target_run_id': 'run_claimed',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'claim_token': 'wrong-token',
            'status': 'completed',
        }
    )
    assert wrong_claim.code != 0
    assert 'claim ownership is not active' in wrong_claim.message
    assert await ledger_snapshot() == before
    appended = await run_append_result(
        {
            'run_id': 'run_1',
            'target_run_id': 'run_claimed',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'claim_token': token,
            'sequence': 2,
            'result': {
                'type': 'tool.call.started',
                'data': {'tool_call_id': 'call_1', 'tool_name': 'weather'},
            },
        }
    )
    finalized = await run_finalize(
        {
            'run_id': 'run_1',
            'target_run_id': 'run_claimed',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'claim_token': token,
            'status': 'completed',
        }
    )

    assert appended.code == 0
    assert finalized.code == 0
    assert finalized.data['status'] == 'completed'


@pytest.mark.asyncio
async def test_run_finalize_basic_path(session_registry, db_engine):
    await _register_session(session_registry, available_apis={'run_finalize': True})
    await _create_run(db_engine)
    handler = _handler(db_engine)
    run_finalize = handler.actions[PluginToRuntimeAction.RUN_FINALIZE.value]

    result = await run_finalize(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'status': 'completed',
            'status_reason': 'done',
            'usage': {'total_tokens': 3},
        }
    )

    assert result.code == 0
    run = AgentRun.model_validate(result.data)
    assert run.status == 'completed'
    assert run.status_reason == 'done'
    assert run.finished_at is not None
    assert run.usage == {'total_tokens': 3}


@pytest.mark.asyncio
async def test_runtime_register_heartbeat_and_list_actions(session_registry, db_engine):
    await _register_session(
        session_registry,
        available_apis={
            'runtime_register': True,
            'runtime_heartbeat': True,
            'runtime_list': True,
        },
    )
    handler = _handler(db_engine)
    runtime_register = handler.actions[PluginToRuntimeAction.RUNTIME_REGISTER.value]
    runtime_heartbeat = handler.actions[PluginToRuntimeAction.RUNTIME_HEARTBEAT.value]
    runtime_list = handler.actions[PluginToRuntimeAction.RUNTIME_LIST.value]

    registered = await runtime_register(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'display_name': 'Runtime 1',
            'capabilities': {'runner': True},
            'labels': {'region': 'test'},
            'metadata': {'slots': 2},
        }
    )

    assert registered.code == 0
    assert registered.data['runtime_id'] == 'runtime_1'
    assert registered.data['capabilities'] == {'runner': True}

    heartbeat = await runtime_heartbeat(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'capabilities': {'runner': True, 'stream': True},
            'labels': {'region': 'test'},
            'metadata': {'active_runs': 1},
        }
    )

    assert heartbeat.code == 0
    assert heartbeat.data['capabilities'] == {'runner': True, 'stream': True}
    assert heartbeat.data['metadata'] == {'slots': 2, 'active_runs': 1}

    page = await runtime_list(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'statuses': ['online'],
            'labels': {'region': 'test'},
        }
    )

    assert page.code == 0
    assert [item['runtime_id'] for item in page.data['items']] == ['runtime_1']


@pytest.mark.asyncio
async def test_run_claim_renew_and_release_actions(session_registry, db_engine):
    await _register_session(
        session_registry,
        available_apis={
            'run_claim': True,
            'run_renew_claim': True,
            'run_release_claim': True,
        },
    )
    await RunLedgerStore(db_engine).create_run(
        run_id='queued_run',
        event_id='evt_queued',
        binding_id='binding_1',
        runner_id='plugin:test/runner/default',
        conversation_id='conv_1',
        bot_id='bot_1',
        workspace_id='workspace-test',
        status='queued',
        queue_name='default',
        priority=5,
    )
    handler = _handler(db_engine)
    run_claim = handler.actions[PluginToRuntimeAction.RUN_CLAIM.value]
    run_renew_claim = handler.actions[PluginToRuntimeAction.RUN_RENEW_CLAIM.value]
    run_release_claim = handler.actions[PluginToRuntimeAction.RUN_RELEASE_CLAIM.value]

    claimed = await run_claim(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'queue_name': 'default',
            'lease_seconds': 30,
        }
    )

    assert claimed.code == 0
    assert claimed.data['run_id'] == 'queued_run'
    assert claimed.data['status'] == 'claimed'
    assert claimed.data['claimed_by_runtime_id'] == 'runtime_1'
    claim_token = claimed.data['claim_token']

    renewed = await run_renew_claim(
        {
            'run_id': 'run_1',
            'target_run_id': 'queued_run',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'claim_token': claim_token,
            'lease_seconds': 60,
        }
    )

    assert renewed.code == 0
    assert 'claim_token' not in renewed.data

    released = await run_release_claim(
        {
            'run_id': 'run_1',
            'target_run_id': 'queued_run',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'claim_token': claim_token,
            'reason': 'done with lease',
        }
    )

    assert released.code == 0
    assert released.data['status'] == 'queued'
    assert released.data['claimed_by_runtime_id'] is None
    assert 'claim_token' not in released.data


@pytest.mark.asyncio
async def test_non_admin_run_claim_is_scoped_to_session_runner_and_conversation(session_registry, db_engine):
    await _register_session(
        session_registry,
        available_apis={'run_claim': True},
    )
    store = RunLedgerStore(db_engine)
    await store.create_run(
        run_id='other_runner_queued',
        event_id='evt_other_runner',
        binding_id='binding_1',
        runner_id='plugin:other/runner/default',
        conversation_id='conv_1',
        bot_id='bot_1',
        workspace_id='workspace-test',
        status='queued',
        queue_name='default',
        priority=30,
    )
    await store.create_run(
        run_id='other_conversation_queued',
        event_id='evt_other_conversation',
        binding_id='binding_1',
        runner_id='plugin:test/runner/default',
        conversation_id='conv_other',
        bot_id='bot_1',
        workspace_id='workspace-test',
        status='queued',
        queue_name='default',
        priority=20,
    )
    await store.create_run(
        run_id='own_queued',
        event_id='evt_own',
        binding_id='binding_1',
        runner_id='plugin:test/runner/default',
        conversation_id='conv_1',
        bot_id='bot_1',
        workspace_id='workspace-test',
        status='queued',
        queue_name='default',
        priority=10,
    )
    handler = _handler(db_engine)
    run_claim = handler.actions[PluginToRuntimeAction.RUN_CLAIM.value]

    spoofed = await run_claim(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'queue_name': 'default',
            'runner_ids': ['plugin:other/runner/default'],
        }
    )
    claimed = await run_claim(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'queue_name': 'default',
        }
    )

    assert spoofed.code != 0
    assert 'not accessible' in spoofed.message.lower()
    assert claimed.code == 0
    assert claimed.data['run_id'] == 'own_queued'


@pytest.mark.asyncio
async def test_non_admin_renew_and_release_reject_cross_runner_claim(session_registry, db_engine, ledger_snapshot):
    await _register_session(
        session_registry,
        available_apis={'run_renew_claim': True, 'run_release_claim': True},
    )
    await _create_run(db_engine)
    await _create_run(
        db_engine,
        run_id='other_claimed',
        conversation_id='conv_1',
        plugin_identity='other/runner',
        runner_id='plugin:other/runner/default',
        available_apis={'run_renew_claim': True, 'run_release_claim': True},
        status='queued',
        queue_name='default',
    )
    store = RunLedgerStore(db_engine)
    claim = await store.claim_next_run(runtime_id='runtime_1', queue_name='default')
    assert claim is not None
    handler = _handler(db_engine)
    run_renew_claim = handler.actions[PluginToRuntimeAction.RUN_RENEW_CLAIM.value]
    run_release_claim = handler.actions[PluginToRuntimeAction.RUN_RELEASE_CLAIM.value]
    before = await ledger_snapshot()

    renewed = await run_renew_claim(
        {
            'run_id': 'run_1',
            'target_run_id': 'other_claimed',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'claim_token': claim['claim_token'],
        }
    )
    assert renewed.code != 0
    assert 'not accessible' in renewed.message.lower()
    assert await ledger_snapshot() == before
    released = await run_release_claim(
        {
            'run_id': 'run_1',
            'target_run_id': 'other_claimed',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'claim_token': claim['claim_token'],
        }
    )

    assert released.code != 0
    assert 'not accessible' in released.message.lower()
    assert await ledger_snapshot() == before


@pytest.mark.asyncio
async def test_non_admin_release_claim_cannot_finalize_run(session_registry, db_engine, ledger_snapshot):
    await _register_session(
        session_registry,
        available_apis={'run_claim': True, 'run_release_claim': True},
    )
    await RunLedgerStore(db_engine).create_run(
        run_id='queued_run',
        event_id='evt_queued',
        binding_id='binding_1',
        runner_id='plugin:test/runner/default',
        conversation_id='conv_1',
        bot_id='bot_1',
        workspace_id='workspace-test',
        status='queued',
        queue_name='default',
    )
    handler = _handler(db_engine)
    run_claim = handler.actions[PluginToRuntimeAction.RUN_CLAIM.value]
    run_release_claim = handler.actions[PluginToRuntimeAction.RUN_RELEASE_CLAIM.value]

    claimed = await run_claim(
        {
            'run_id': 'run_1',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'queue_name': 'default',
        }
    )
    assert claimed.code == 0
    before = await ledger_snapshot()

    released = await run_release_claim(
        {
            'run_id': 'run_1',
            'target_run_id': 'queued_run',
            'caller_plugin_identity': 'test/runner',
            'runtime_id': 'runtime_1',
            'claim_token': claimed.data['claim_token'],
            'status': 'completed',
        }
    )

    assert released.code != 0
    assert 'use run_finalize' in released.message
    assert await ledger_snapshot() == before


@pytest.mark.asyncio
async def test_handoff_only_allows_live_self_status_even_for_runner_admin(session_registry, db_engine):
    private = 'eba_private'
    store = RunLedgerStore(db_engine)
    target = dict(
        run_id=private,
        workspace_id='workspace-test',
        runner_id='plugin:test/runner/default',
        agent_id='agent',
        binding_id='eba:agent',
        event_id=private,
    )
    await store.accept_handoff(
        **target,
        payload={'owner': ['account', 'owner'], 'fingerprint': 'request'},
        deadline_at=datetime.datetime.now(datetime.timezone.utc).timestamp() + 60,
        hold=AsyncMock(),
    )
    claim = await store.claim_handoff(workspace_id='workspace-test')
    await store.create_run(
        **target,
        handoff_token=claim['claim_token'],
        authorization={'plugin_identity': 'test/runner', 'available_apis': {'run_get': True}},
    )
    await _create_run(db_engine, run_id='pvt_direct')
    await _create_run(db_engine, run_id='ebaXordinary')
    actions = _handler(
        db_engine,
        admin_plugins=[{'identity': 'test/runner', 'permissions': ['runner:admin']}],
    ).actions
    caller = {'caller_plugin_identity': 'test/runner'}
    page = await actions[PluginToRuntimeAction.RUN_LIST.value](caller)
    assert page.code == 0
    assert page.data['total_count'] == 1
    assert [item['run_id'] for item in page.data['items']] == ['ebaXordinary']
    for target_id in (private, 'pvt_direct'):
        details = {'target_run_id': target_id, **caller}
        for action in ('run_get', 'run_events_page', 'run_cancel', 'run_finalize', 'run_retry', 'run_resume'):
            denied = await actions[action](
                dict(details, status='completed') if action == 'run_finalize' else details.copy()
            )
            assert denied.code != 0 and 'not found' in denied.message, action
    current = {'run_id': private, **caller}
    assert (await actions['run_get'](current)).code != 0
    await _register_session(session_registry, run_id=private, available_apis={'run_get': True})
    result = await actions['run_get'](current)
    assert result.code == 0
    assert result.data == {'run_id': private, 'status': 'running', 'cancel_requested_at': None}
    assert AgentRun.model_validate(result.data).run_id == private
    assert (await actions['run_events_page'](current)).code != 0
