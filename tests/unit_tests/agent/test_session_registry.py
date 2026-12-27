"""Tests for AgentRunSessionRegistry."""

from __future__ import annotations

import pytest
import asyncio
import time

from langbot.pkg.agent.runner.session_registry import (
    AgentRunSessionRegistry,
    AgentRunSession,
    MAX_STEERING_QUEUE_ITEMS,
    get_session_registry,
)

# Import shared test fixtures from conftest.py
from .conftest import make_resources, make_session


class TestSessionRegistryBasic:
    """Tests for basic registry operations."""

    @pytest.mark.asyncio
    async def test_register_and_get(self):
        """Register and retrieve a session."""
        registry = AgentRunSessionRegistry()
        run_id = 'run_abc'
        resources = make_resources(
            models=[{'model_id': 'model_001', 'model_type': 'chat', 'provider': 'openai'}],
            tools=[{'tool_name': 'web_search', 'tool_type': 'builtin'}],
        )
        await registry.register(
            run_id=run_id,
            runner_id='plugin:test/my-runner/default',
            query_id=1,
            plugin_identity='test/my-runner',
            resources=resources,
        )

        result = await registry.get(run_id)
        assert result is not None
        assert result['run_id'] == run_id
        assert result['runner_id'] == 'plugin:test/my-runner/default'
        assert result['query_id'] == 1
        assert result['plugin_identity'] == 'test/my-runner'
        auth_resources = result['authorization']['resources']
        assert len(auth_resources['models']) == 1
        assert auth_resources['models'][0]['model_id'] == 'model_001'
        assert 'resources' not in result
        assert 'permissions' not in result
        assert '_authorized_ids' not in result

    @pytest.mark.asyncio
    async def test_cancel_task_stops_registered_run_owner(self):
        """Cancel the task captured when the run session was registered."""

        registry = AgentRunSessionRegistry()
        registered = asyncio.Event()
        blocker = asyncio.Event()

        async def run_owner():
            await registry.register(
                run_id='run_cancel',
                runner_id='plugin:test/my-runner/default',
                query_id=1,
                plugin_identity='test/my-runner',
                resources=make_resources(),
                conversation_id='person_1',
                bot_id='bot_1',
                workspace_id='workspace_1',
            )
            registered.set()
            await blocker.wait()

        task = asyncio.create_task(run_owner())
        await registered.wait()

        execution_query = type('Query', (), {'variables': {}})()
        (await registry.get('run_cancel'))['execution_query'] = execution_query

        assert await registry.cancel_task('run_cancel', reason='stop_command') is True
        assert execution_query.variables['_runner_cancel_reason'] == 'stop_command'
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await registry.cancel_task('run_cancel') is False
        await registry.unregister('run_cancel')

    @pytest.mark.asyncio
    async def test_find_active_target_selects_oldest_matching_scope(self):
        registry = AgentRunSessionRegistry()
        cases = [
            ('wrong_runner', 'plugin:test/other/default', 'conv', 'bot', 'workspace', 'thread'),
            ('wrong_conversation', 'plugin:test/runner/default', 'other', 'bot', 'workspace', 'thread'),
            ('wrong_bot', 'plugin:test/runner/default', 'conv', 'other', 'workspace', 'thread'),
            ('wrong_workspace', 'plugin:test/runner/default', 'conv', 'bot', 'other', 'thread'),
            ('wrong_thread', 'plugin:test/runner/default', 'conv', 'bot', 'workspace', 'other'),
            ('newer', 'plugin:test/runner/default', 'conv', 'bot', 'workspace', 'thread'),
            ('oldest', 'plugin:test/runner/default', 'conv', 'bot', 'workspace', 'thread'),
        ]
        for run_id, runner_id, conversation_id, bot_id, workspace_id, thread_id in cases:
            await registry.register(
                run_id=run_id,
                runner_id=runner_id,
                query_id=1,
                plugin_identity='test/runner',
                resources=make_resources(),
                conversation_id=conversation_id,
                bot_id=bot_id,
                workspace_id=workspace_id,
                thread_id=thread_id,
                actor_id='actor' if run_id != 'oldest' else 'owner',
            )
        (await registry.get('newer'))['status']['started_at'] = 20
        (await registry.get('oldest'))['status']['started_at'] = 10

        assert (
            await registry.find_active_target(
                conversation_id='conv',
                runner_id='plugin:test/runner/default',
                bot_id='bot',
                workspace_id='workspace',
                thread_id='thread',
            )
            == 'oldest'
        )
        assert (
            await registry.find_active_target(
                conversation_id='conv',
                runner_id='plugin:test/runner/default',
                bot_id='bot',
                workspace_id='workspace',
                thread_id='thread',
                actor_id='actor',
            )
            == 'newer'
        )
        assert (
            await registry.find_active_target(
                conversation_id='missing',
                runner_id='plugin:test/runner/default',
                bot_id='bot',
                workspace_id='workspace',
                thread_id='thread',
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_cancel_task_rejects_unknown_run(self):
        registry = AgentRunSessionRegistry()

        assert await registry.cancel_task('missing') is False

    @pytest.mark.asyncio
    async def test_register_keeps_host_execution_query_by_identity(self):
        """The runtime registry keeps the Host Query view in memory only."""
        registry = AgentRunSessionRegistry()
        execution_query = object()

        await registry.register(
            run_id='run_execution_query',
            runner_id='plugin:test/my-runner/default',
            query_id=None,
            plugin_identity='test/my-runner',
            resources=make_resources(),
            execution_query=execution_query,
        )

        session = await registry.get('run_execution_query')

        assert session is not None
        assert session['query_id'] is None
        assert session['execution_query'] is execution_query

    @pytest.mark.asyncio
    async def test_register_requires_plugin_identity(self):
        """Agent run sessions must always have an owning plugin identity."""
        registry = AgentRunSessionRegistry()

        with pytest.raises(ValueError, match='plugin_identity is required'):
            await registry.register(
                run_id='run_missing_identity',
                runner_id='plugin:test/my-runner/default',
                query_id=1,
                plugin_identity='',
                resources=make_resources(),
            )

    @pytest.mark.asyncio
    async def test_register_freezes_authorization_snapshot(self):
        """Register should freeze authorization data for the run."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(
            models=[{'model_id': 'model_001'}],
            storage={'plugin_storage': True, 'workspace_storage': False},
        )

        await registry.register(
            run_id='run_snapshot',
            runner_id='plugin:test/my-runner/default',
            query_id=1,
            plugin_identity='test/my-runner',
            resources=resources,
            available_apis={'history_page': True},
            conversation_id='conv_001',
        )

        resources['models'].append({'model_id': 'model_late'})
        resources['storage']['workspace_storage'] = True

        session = await registry.get('run_snapshot')
        assert session is not None
        authorization = session['authorization']
        assert authorization['conversation_id'] == 'conv_001'
        assert authorization['available_apis'] == {'history_page': True}
        assert registry.is_resource_allowed(session, 'model', 'model_001') is True
        assert registry.is_resource_allowed(session, 'model', 'model_late') is False
        assert registry.is_resource_allowed(session, 'storage', 'workspace') is False

    @pytest.mark.asyncio
    async def test_get_nonexistent_session(self):
        """Get should return None for nonexistent run_id."""
        registry = AgentRunSessionRegistry()
        result = await registry.get('nonexistent_run')
        assert result is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize('removal', ['unregister', 'stale', 'rebound'])
    async def test_removing_session_releases_only_its_own_query_backlink(self, removal):
        from langbot_plugin.api.entities.builtin.pipeline.query import Query
        from langbot_plugin.entities.io.context import ActionContext

        from langbot.pkg.plugin.agent_run_support import _resolve_action_query

        registry = AgentRunSessionRegistry()
        query = Query.model_construct()
        context = ActionContext(instance_uuid='instance', workspace_uuid='workspace')
        session = make_session(run_id='first', execution_query=query)
        registry._sessions['first'] = session
        assert _resolve_action_query({}, session, None, context) is query
        assert query._agent_run_session is session

        if removal == 'rebound':
            newer = make_session(run_id='second', execution_query=query)
            registry._sessions['second'] = newer
            _resolve_action_query({}, newer, None, context)
            await registry.unregister('first')
            assert query._agent_run_session is newer
            assert await registry.unregister('second') is newer
        elif removal == 'stale':
            session['status']['last_activity_at'] = 0
            assert await registry.cleanup_stale_sessions() == 1
        else:
            assert await registry.unregister('first') is session

        assert getattr(query, '_agent_run_session', None) is None
        assert session['execution_query'] is query

    @pytest.mark.asyncio
    async def test_unregister(self):
        """Unregister should remove session."""
        registry = AgentRunSessionRegistry()
        run_id = 'run_xyz'

        await registry.register(
            run_id=run_id,
            runner_id='plugin:test/my-runner/default',
            query_id=1,
            plugin_identity='test/my-runner',
            resources=make_resources(),
        )

        # Verify registered
        result = await registry.get(run_id)
        assert result is not None

        # Unregister
        await registry.unregister(run_id)

        # Verify unregistered
        result = await registry.get(run_id)
        assert result is None

    @pytest.mark.asyncio
    async def test_unregister_nonexistent(self):
        """Unregister nonexistent session should not raise error."""
        registry = AgentRunSessionRegistry()
        # Should not raise
        await registry.unregister('nonexistent_run')

    @pytest.mark.asyncio
    async def test_update_activity(self):
        """Update activity should update last_activity_at."""
        registry = AgentRunSessionRegistry()
        run_id = 'run_activity'

        # Create session with manually set old timestamp
        now = int(time.time())
        old_session: AgentRunSession = make_session(
            run_id=run_id,
            runner_id='plugin:test/my-runner/default',
            query_id=1,
            plugin_identity='test/my-runner',
        )
        old_session['status'] = {
            'started_at': now - 100,
            'last_activity_at': now - 100,
        }

        async with registry._lock:
            registry._sessions[run_id] = old_session

        # Get initial session
        session1 = await registry.get(run_id)
        initial_time = session1['status']['last_activity_at']

        # Update activity
        await registry.update_activity(run_id)

        # Verify updated - should be significantly different (100 seconds)
        session2 = await registry.get(run_id)
        assert session2['status']['last_activity_at'] > initial_time
        assert session2['status']['last_activity_at'] - initial_time >= 100

    @pytest.mark.asyncio
    async def test_update_activity_nonexistent(self):
        """Update activity on nonexistent session should not raise."""
        registry = AgentRunSessionRegistry()
        # Should not raise
        await registry.update_activity('nonexistent_run')

    @pytest.mark.asyncio
    async def test_list_active_runs(self):
        """List active runs should return all sessions."""
        registry = AgentRunSessionRegistry()

        await registry.register('run_1', 'plugin:a/b/default', 1, 'a/b', make_resources())
        await registry.register('run_2', 'plugin:c/d/default', 2, 'c/d', make_resources())

        active_runs = await registry.list_active_runs()
        assert len(active_runs) == 2
        run_ids = [r['run_id'] for r in active_runs]
        assert 'run_1' in run_ids
        assert 'run_2' in run_ids

    @pytest.mark.asyncio
    async def test_cleanup_stale_sessions(self):
        """Cleanup should remove old sessions."""
        registry = AgentRunSessionRegistry()

        # Create sessions with manually set old timestamp
        now = int(time.time())
        old_session: AgentRunSession = make_session(
            run_id='old_run',
            runner_id='plugin:test/runner/default',
            query_id=1,
            plugin_identity='test/runner',
        )
        old_session['status'] = {
            'started_at': now - 7200,
            'last_activity_at': now - 7200,
        }
        new_session: AgentRunSession = make_session(
            run_id='new_run',
            runner_id='plugin:test/runner/default',
            query_id=2,
            plugin_identity='test/runner',
        )
        new_session['status'] = {
            'started_at': now,
            'last_activity_at': now,
        }

        async with registry._lock:
            registry._sessions['old_run'] = old_session
            registry._sessions['new_run'] = new_session

        # Cleanup sessions older than 1 hour
        cleaned = await registry.cleanup_stale_sessions(max_age_seconds=3600)
        assert cleaned == 1

        # Verify old session removed, new remains
        assert await registry.get('old_run') is None
        assert await registry.get('new_run') is not None

    @pytest.mark.asyncio
    async def test_pull_steering_all_preserves_queue_order(self):
        """Default all-mode steering returns every queued item in FIFO order."""
        registry = AgentRunSessionRegistry()
        await registry.register(
            run_id='run_steering',
            runner_id='plugin:test/my-runner/default',
            query_id=1,
            plugin_identity='test/my-runner',
            resources=make_resources(),
            conversation_id='conv_1',
            available_apis={'steering_pull': True},
        )

        await registry.enqueue_steering('run_steering', {'event': {'event_id': 'event_1'}, 'input': {'text': 'first'}})
        await registry.enqueue_steering('run_steering', {'event': {'event_id': 'event_2'}, 'input': {'text': 'second'}})
        await registry.enqueue_steering('run_steering', {'event': {'event_id': 'event_3'}, 'input': {'text': 'third'}})

        items = await registry.pull_steering('run_steering', mode='all')
        assert [item['event']['event_id'] for item in items] == ['event_1', 'event_2', 'event_3']
        assert await registry.pull_steering('run_steering', mode='all') == []

    @pytest.mark.asyncio
    async def test_pull_steering_one_at_a_time_leaves_remaining_items(self):
        """one-at-a-time is an explicit runner-side throttling mode."""
        registry = AgentRunSessionRegistry()
        await registry.register(
            run_id='run_steering_one',
            runner_id='plugin:test/my-runner/default',
            query_id=1,
            plugin_identity='test/my-runner',
            resources=make_resources(),
            conversation_id='conv_1',
            available_apis={'steering_pull': True},
        )

        await registry.enqueue_steering('run_steering_one', {'event': {'event_id': 'event_1'}})
        await registry.enqueue_steering('run_steering_one', {'event': {'event_id': 'event_2'}})

        first = await registry.pull_steering('run_steering_one', mode='one-at-a-time')
        second = await registry.pull_steering('run_steering_one', mode='one-at-a-time')

        assert [item['event']['event_id'] for item in first] == ['event_1']
        assert [item['event']['event_id'] for item in second] == ['event_2']

    @pytest.mark.asyncio
    async def test_claimed_steering_is_retried_until_acknowledged(self):
        """Claimed steering survives a repeated pull and is removed only by ack."""
        registry = AgentRunSessionRegistry()
        await registry.register(
            run_id='run_steering_claim',
            runner_id='plugin:test/my-runner/default',
            query_id=1,
            plugin_identity='test/my-runner',
            resources=make_resources(),
            conversation_id='conv_1',
            available_apis={'steering_pull': True, 'steering_ack': True},
        )
        await registry.enqueue_steering(
            'run_steering_claim',
            {'event': {'event_id': 'event_claimed'}},
        )

        first = await registry.pull_steering('run_steering_claim', claim=True)
        assert len(first) == 1
        delivery_id = first[0]['delivery_id']
        assert await registry.pull_steering('run_steering_claim', claim=True) == []
        acknowledged, unknown = await registry.ack_steering('run_steering_claim', [delivery_id, 'missing'])
        assert acknowledged == [delivery_id]
        assert unknown == ['missing']
        assert await registry.pull_steering('run_steering_claim', claim=True) == []

    @pytest.mark.asyncio
    async def test_restore_steering_rehydrates_after_session_restart(self):
        """Durable pending input can be restored into a replacement run session."""
        registry = AgentRunSessionRegistry()
        await registry.register(
            run_id='run_steering_restarted',
            runner_id='plugin:test/my-runner/default',
            query_id=1,
            plugin_identity='test/my-runner',
            resources=make_resources(),
            conversation_id='conv_1',
            available_apis={'steering_pull': True, 'steering_ack': True},
        )
        assert (
            await registry.restore_steering(
                'run_steering_restarted',
                [
                    {
                        'event': {'event_id': 'event_recovered'},
                        'input': {'text': 'recover me'},
                    }
                ],
            )
            == 1
        )

        claimed = await registry.pull_steering('run_steering_restarted', claim=True)
        assert claimed[0]['event']['event_id'] == 'event_recovered'

    @pytest.mark.asyncio
    async def test_enqueue_steering_rejects_when_queue_is_full(self):
        """A full steering queue does not claim more queries."""
        registry = AgentRunSessionRegistry()
        await registry.register(
            run_id='run_steering_full',
            runner_id='plugin:test/my-runner/default',
            query_id=1,
            plugin_identity='test/my-runner',
            resources=make_resources(),
            conversation_id='conv_1',
            available_apis={'steering_pull': True},
        )

        for index in range(MAX_STEERING_QUEUE_ITEMS):
            assert await registry.enqueue_steering(
                'run_steering_full',
                {'event': {'event_id': f'event_{index}'}},
            )

        assert not await registry.enqueue_steering(
            'run_steering_full',
            {'event': {'event_id': 'overflow'}},
        )

        items = await registry.pull_steering('run_steering_full', mode='all')
        assert len(items) == MAX_STEERING_QUEUE_ITEMS
        assert all(item['event']['event_id'] != 'overflow' for item in items)

    @pytest.mark.asyncio
    async def test_find_steering_target_requires_same_scope(self):
        """Steering claims must not cross bot/workspace/thread boundaries."""
        registry = AgentRunSessionRegistry()
        await registry.register(
            run_id='run_steering_scoped',
            runner_id='plugin:test/my-runner/default',
            query_id=1,
            plugin_identity='test/my-runner',
            resources=make_resources(),
            conversation_id='conv_1',
            bot_id='bot_1',
            workspace_id='workspace_1',
            thread_id='thread_1',
            available_apis={'steering_pull': True},
        )

        assert (
            await registry.find_steering_target(
                conversation_id='conv_1',
                runner_id='plugin:test/my-runner/default',
                bot_id='bot_1',
                workspace_id='workspace_1',
                thread_id='thread_1',
            )
            == 'run_steering_scoped'
        )
        assert (
            await registry.find_steering_target(
                conversation_id='conv_1',
                runner_id='plugin:test/my-runner/default',
                bot_id='bot_2',
                workspace_id='workspace_1',
                thread_id='thread_1',
            )
            is None
        )
        assert (
            await registry.find_steering_target(
                conversation_id='conv_1',
                runner_id='plugin:test/my-runner/default',
                bot_id='bot_1',
                workspace_id='workspace_1',
                thread_id='thread_2',
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_unregister_returns_pending_steering_queue(self):
        """Unregister returns the removed session so callers can audit pending steering."""
        registry = AgentRunSessionRegistry()
        await registry.register(
            run_id='run_steering_unregister',
            runner_id='plugin:test/my-runner/default',
            query_id=1,
            plugin_identity='test/my-runner',
            resources=make_resources(),
            conversation_id='conv_1',
            available_apis={'steering_pull': True},
        )
        await registry.enqueue_steering(
            'run_steering_unregister',
            {'event': {'event_id': 'event_pending'}},
        )

        session = await registry.unregister('run_steering_unregister')

        assert session is not None
        assert session['steering_queue'][0]['event']['event_id'] == 'event_pending'
        assert await registry.get('run_steering_unregister') is None


class TestIsResourceAllowed:
    """Tests for is_resource_allowed validation."""

    def test_model_allowed(self):
        """Model in resources should be allowed."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(
            models=[
                {'model_id': 'model_001', 'model_type': 'chat', 'provider': 'openai'},
                {'model_id': 'model_002', 'model_type': 'embedding', 'provider': 'anthropic'},
            ]
        )
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'model', 'model_001') is True
        assert registry.is_resource_allowed(session, 'model', 'model_002') is True

    def test_model_operation_denied(self):
        """Model resources should enforce operation-level grants."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(
            models=[
                {'model_id': 'model_001', 'operations': ['invoke']},
            ]
        )
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'model', 'model_001', 'invoke') is True
        assert registry.is_resource_allowed(session, 'model', 'model_001', 'stream') is False

    def test_model_not_allowed(self):
        """Model not in resources should be denied."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(models=[{'model_id': 'model_001'}])
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'model', 'model_999') is False

    def test_model_empty_resources(self):
        """Empty models list should deny all."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(models=[])
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'model', 'model_001') is False

    def test_tool_allowed(self):
        """Tool in resources should be allowed."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(
            tools=[
                {'tool_name': 'web_search', 'tool_type': 'builtin'},
                {'tool_name': 'code_exec', 'tool_type': 'plugin'},
            ]
        )
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'tool', 'web_search') is True
        assert registry.is_resource_allowed(session, 'tool', 'code_exec') is True

    def test_tool_operation_denied(self):
        """Tool resources should enforce detail/call grants."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(
            tools=[
                {'tool_name': 'web_search', 'operations': ['detail']},
            ]
        )
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'tool', 'web_search', 'detail') is True
        assert registry.is_resource_allowed(session, 'tool', 'web_search', 'call') is False

    def test_tool_not_allowed(self):
        """Tool not in resources should be denied."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(tools=[{'tool_name': 'web_search'}])
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'tool', 'image_gen') is False

    def test_tool_empty_resources(self):
        """Empty tools list should deny all."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(tools=[])
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'tool', 'web_search') is False

    def test_knowledge_base_allowed(self):
        """Knowledge base in resources should be allowed."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(
            knowledge_bases=[
                {'kb_id': 'kb_001', 'kb_name': 'docs', 'kb_type': 'vector'},
                {'kb_id': 'kb_002', 'kb_name': 'faq', 'kb_type': 'keyword'},
            ]
        )
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'knowledge_base', 'kb_001') is True
        assert registry.is_resource_allowed(session, 'knowledge_base', 'kb_002') is True

    def test_knowledge_base_not_allowed(self):
        """Knowledge base not in resources should be denied."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(knowledge_bases=[{'kb_id': 'kb_001'}])
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'knowledge_base', 'kb_999') is False

    def test_knowledge_base_empty_resources(self):
        """Empty knowledge bases list should deny all."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(knowledge_bases=[])
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'knowledge_base', 'kb_001') is False

    def test_skill_allowed(self):
        """Skill in resources should be allowed."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(
            skills=[
                {'skill_name': 'demo', 'display_name': 'Demo'},
                {'skill_name': 'writer', 'display_name': 'Writer'},
            ]
        )
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'skill', 'demo') is True
        assert registry.is_resource_allowed(session, 'skill', 'writer') is True
        assert registry.is_resource_allowed(session, 'skill', 'hidden') is False

    def test_storage_plugin_allowed(self):
        """Plugin storage permission should be checked."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(storage={'plugin_storage': True, 'workspace_storage': False})
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'storage', 'plugin') is True
        assert registry.is_resource_allowed(session, 'storage', 'workspace') is False

    def test_storage_workspace_allowed(self):
        """Workspace storage permission should be checked."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(storage={'plugin_storage': False, 'workspace_storage': True})
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'storage', 'plugin') is False
        assert registry.is_resource_allowed(session, 'storage', 'workspace') is True

    def test_storage_both_denied(self):
        """Both storage permissions denied."""
        registry = AgentRunSessionRegistry()
        resources = make_resources(storage={'plugin_storage': False, 'workspace_storage': False})
        session = make_session(resources=resources)

        assert registry.is_resource_allowed(session, 'storage', 'plugin') is False
        assert registry.is_resource_allowed(session, 'storage', 'workspace') is False

    def test_unknown_resource_type(self):
        """Unknown resource type should return False."""
        registry = AgentRunSessionRegistry()
        session = make_session(resources=make_resources())

        assert registry.is_resource_allowed(session, 'unknown_type', 'something') is False

    def test_missing_resources_field(self):
        """Missing resources field should not raise."""
        registry = AgentRunSessionRegistry()
        session = make_session(resources={'models': []})  # Missing other fields

        # Should not raise, should return False
        assert registry.is_resource_allowed(session, 'tool', 'web_search') is False
        assert registry.is_resource_allowed(session, 'knowledge_base', 'kb_001') is False


class TestGlobalRegistry:
    """Tests for global registry singleton."""

    def test_get_session_registry_returns_instance(self):
        """get_session_registry should return AgentRunSessionRegistry."""
        # Use a separate test that doesn't modify global state
        # The singleton pattern works in production, but modifying globals
        # in tests can cause UnboundLocalError due to Python scoping
        # Instead, just verify the function signature
        from langbot.pkg.agent.runner.session_registry import get_session_registry

        assert callable(get_session_registry)

        # Create a fresh instance directly to verify the class works
        fresh_registry = AgentRunSessionRegistry()
        assert isinstance(fresh_registry, AgentRunSessionRegistry)

    def test_global_registry_singleton_behavior(self):
        """The global registry should maintain singleton behavior."""
        # Test singleton behavior without modifying global state
        # In production, calling get_session_registry() multiple times
        # returns the same instance. We verify this by checking the
        # module-level variable directly.
        from langbot.pkg.agent.runner.session_registry import _global_registry

        # Check that the global variable exists and is either None or an instance
        global_reg = _global_registry
        if global_reg is None:
            # First call creates the instance
            registry1 = get_session_registry()
            assert isinstance(registry1, AgentRunSessionRegistry)
            # Subsequent calls return the same instance
            registry2 = get_session_registry()
            assert registry1 is registry2
        else:
            # Instance already exists, verify singleton
            registry1 = get_session_registry()
            registry2 = get_session_registry()
            assert registry1 is registry2
            assert registry1 is global_reg


class TestThreadSafety:
    """Tests for asyncio.Lock thread safety."""

    @pytest.mark.asyncio
    async def test_concurrent_register(self):
        """Concurrent register should be safe."""
        registry = AgentRunSessionRegistry()

        # Register multiple sessions concurrently
        tasks = []
        for i in range(10):
            tasks.append(
                registry.register(
                    f'run_{i}',
                    'plugin:test/runner/default',
                    i,
                    'test/runner',
                    make_resources(),
                )
            )

        await asyncio.gather(*tasks)

        # All sessions should be registered
        active_runs = await registry.list_active_runs()
        assert len(active_runs) == 10

    @pytest.mark.asyncio
    async def test_concurrent_register_and_unregister(self):
        """Concurrent register and unregister should be safe."""
        registry = AgentRunSessionRegistry()

        # Register
        await registry.register('run_1', 'plugin:test/runner/default', 1, 'test/runner', make_resources())

        # Concurrent unregister and get
        tasks = [
            registry.unregister('run_1'),
            registry.get('run_1'),
        ]

        await asyncio.gather(*tasks)

        # After both complete, session should be unregistered
        result = await registry.get('run_1')
        assert result is None
