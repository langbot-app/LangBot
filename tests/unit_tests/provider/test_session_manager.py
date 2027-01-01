"""Unit tests for SessionManager.

Tests cover:
- Session creation and retrieval
- Conversation creation with prompts
- Session concurrency semaphore
"""

from __future__ import annotations

import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from importlib import import_module

import langbot_plugin.api.entities.builtin.provider.session as provider_session
import langbot_plugin.api.entities.builtin.provider.message as provider_message
import langbot_plugin.api.entities.builtin.provider.prompt as provider_prompt

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.pipeline.pool import (
    ExecutionContextMismatchError,
    ExecutionContextRequiredError,
)


@pytest.fixture
def reset_generation(monkeypatch):
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr('langbot.pkg.agent.runner.context_reset.get_reset_generation', lookup)
    return lookup


TEST_BOT_UUID = 'bot-123'


def make_manager(*, concurrency=5):
    config = SimpleNamespace(data={'concurrency': {'session': concurrency}})
    return get_session_module().SessionManager(SimpleNamespace(instance_config=config))


def scoped_query(
    *,
    workspace_uuid='workspace-test',
    bot_uuid=TEST_BOT_UUID,
    placement_generation=1,
    pipeline_uuid=None,
):
    """Create a small Query-like object with a complete trusted scope."""
    context = ExecutionContext(
        instance_uuid='instance-test',
        workspace_uuid=workspace_uuid,
        placement_generation=placement_generation,
        bot_uuid=bot_uuid,
        pipeline_uuid=pipeline_uuid,
        query_uuid=f'query-{workspace_uuid}-{bot_uuid}',
    )
    return SimpleNamespace(
        launcher_type=provider_session.LauncherTypes.PERSON,
        launcher_id='same-launcher',
        sender_id='same-sender',
        bot_uuid=bot_uuid,
        _execution_context=context,
    )


def get_session_module():
    """Lazy import to avoid circular import issues."""
    return import_module('langbot.pkg.provider.session.sessionmgr')


class TestSessionManagerGetSession:
    @pytest.mark.asyncio
    async def test_person_session_reuses_capacity_until_a_slot_is_released(self):
        manager = make_manager(concurrency=2)
        await manager.initialize()
        query = scoped_query()
        session = await manager.get_session(query)
        assert session.launcher_type == query.launcher_type
        assert session.launcher_id == query.launcher_id
        assert session.sender_id == query.sender_id
        assert await manager.get_session(query) is session
        assert len(manager.session_list) == 1

        async with session._semaphore:
            assert not session._semaphore.locked()
            async with session._semaphore:
                assert session._semaphore.locked()
            assert not session._semaphore.locked()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('mode', [None, 'member', 'group'])
    async def test_group_members(self, mode):
        from langbot.pkg.agent.runner.query_entry_adapter import QueryEntryAdapter

        manager = make_manager()
        query = scoped_query()
        query.launcher_type = provider_session.LauncherTypes.GROUP
        query.pipeline_config = {'ai': {'runner': {'group-context': mode}}} if mode else {}
        sessions, ids = [], []
        for sender in ('a', 'b', 'a'):
            query.sender_id = sender
            sessions.append(await manager.get_session(query))
            ids.append(QueryEntryAdapter._build_conversation_context(query).session_id)
        assert sessions[0] is sessions[2]
        assert (sessions[0] is sessions[1]) == (mode == 'group')
        assert ids[0] == ids[2]
        assert (ids[0] == ids[1]) == (mode == 'group')

    @pytest.mark.asyncio
    @pytest.mark.parametrize('field', ['launcher_id', 'launcher_type'])
    async def test_distinct_launchers_do_not_share_sessions(self, field):
        manager = make_manager()
        first = await manager.get_session(scoped_query())
        other = scoped_query()
        if field == 'launcher_id':
            other.launcher_id = 'other-launcher'
        else:
            other.launcher_type = provider_session.LauncherTypes.GROUP
        assert await manager.get_session(other) is not first
        assert len(manager.session_list) == 2


@pytest.mark.asyncio
async def test_conversation_reuses_history_only_within_the_same_pipeline():
    manager = make_manager()
    query = scoped_query()
    session = await manager.get_session(query)
    prompt = [{'role': 'system', 'content': 'System message'}, {'role': 'user', 'content': 'User message'}]
    first = await manager.get_conversation(query, session, prompt, 'pipeline-1', query.bot_uuid)
    assert first.pipeline_uuid == 'pipeline-1'
    assert first.bot_uuid == query.bot_uuid
    assert first.prompt.name == 'default'
    assert [(message.role, message.content) for message in first.prompt.messages] == [
        ('system', 'System message'),
        ('user', 'User message'),
    ]
    assert first.messages == []

    first.messages.append(provider_message.Message(role='assistant', content='previous answer'))
    same = await manager.get_conversation(query, session, prompt, 'pipeline-1', query.bot_uuid)
    assert same is first
    assert [message.content for message in same.messages] == ['previous answer']
    assert len(session.conversations) == 1

    switched = await manager.get_conversation(query, session, prompt[:1], 'pipeline-2', query.bot_uuid)
    assert switched is not first
    assert switched.pipeline_uuid == 'pipeline-2'
    assert switched.messages == []
    assert [message.content for message in switched.prompt.messages] == ['System message']
    assert len(session.conversations) == 2
    assert session.using_conversation is switched


class TestSessionManagerWorkspaceIsolation:
    """Regression coverage for workspace, bot, and placement fencing."""

    @pytest.mark.asyncio
    async def test_get_session_requires_trusted_query_scope(self):
        query = SimpleNamespace(
            launcher_type=provider_session.LauncherTypes.PERSON,
            launcher_id='same-launcher',
            sender_id='same-sender',
            bot_uuid=TEST_BOT_UUID,
        )

        with pytest.raises(ExecutionContextRequiredError):
            await make_manager().get_session(query)

    @pytest.mark.asyncio
    async def test_same_launcher_in_two_workspaces_does_not_share_session(self):
        manager = make_manager()

        first = await manager.get_session(scoped_query(workspace_uuid='workspace-a'))
        second = await manager.get_session(scoped_query(workspace_uuid='workspace-b'))

        assert first is not second
        assert len(manager.session_list) == 2

    @pytest.mark.asyncio
    async def test_same_launcher_in_two_bots_does_not_share_session(self):
        manager = make_manager()

        first = await manager.get_session(scoped_query(bot_uuid='bot-a'))
        second = await manager.get_session(scoped_query(bot_uuid='bot-b'))

        assert first is not second

    @pytest.mark.asyncio
    async def test_new_placement_generation_does_not_reuse_old_session(self):
        manager = make_manager()

        first = await manager.get_session(scoped_query(placement_generation=1))
        second = await manager.get_session(scoped_query(placement_generation=2))

        assert first is not second

    @pytest.mark.asyncio
    async def test_conversation_rejects_session_from_another_workspace(self):
        manager = make_manager()
        query_a = scoped_query(workspace_uuid='workspace-a')
        query_b = scoped_query(workspace_uuid='workspace-b')
        session_a = await manager.get_session(query_a)

        with pytest.raises(ExecutionContextMismatchError):
            await manager.get_conversation(query_b, session_a, [], 'pipeline-1', TEST_BOT_UUID)

    @pytest.mark.asyncio
    async def test_conversation_rejects_substituted_bot_argument(self):
        manager = make_manager()
        query = scoped_query(bot_uuid='bot-a')
        session = await manager.get_session(query)

        with pytest.raises(ExecutionContextMismatchError):
            await manager.get_conversation(query, session, [], 'pipeline-1', 'bot-b')

    @pytest.mark.asyncio
    async def test_per_workspace_capacity_evicts_oldest_idle_session(self):
        manager = make_manager()
        manager.ap.instance_config.data['system'] = {
            'session_retention': {
                'max_entries': 10,
                'max_entries_per_workspace': 2,
            }
        }
        queries = []
        sessions = []
        for index in range(3):
            query = scoped_query()
            query.launcher_id = f'launcher-{index}'
            queries.append(query)
            sessions.append(await manager.get_session(query))

        assert len(manager.session_list) == 2
        assert all(session is not sessions[0] for session in manager.session_list)
        assert sessions[1:] == manager.session_list
        assert await manager.get_session(queries[-1]) is manager.session_list[-1]

    @pytest.mark.asyncio
    async def test_new_session_does_not_scan_other_workspace_sessions(self):
        manager = make_manager()
        manager.ap.instance_config.data['system'] = {
            'session_retention': {
                'max_entries': 600,
                'max_entries_per_workspace': 2,
            }
        }
        for index in range(512):
            query = scoped_query(workspace_uuid=f'workspace-{index}')
            query.launcher_id = f'launcher-{index}'
            await manager.get_session(query)

        class NoGlobalIterationDict(dict):
            def __iter__(self):
                raise AssertionError('global session index iteration is forbidden')

            def items(self):
                raise AssertionError('global session index iteration is forbidden')

            def values(self):
                raise AssertionError('global session index iteration is forbidden')

        manager._session_index = NoGlobalIterationDict(manager._session_index)
        query = scoped_query(workspace_uuid='workspace-new')
        query.launcher_id = 'launcher-new'

        session = await manager.get_session(query)

        assert session.workspace_uuid == 'workspace-new'
        assert len(manager._session_index) == 513

    @pytest.mark.asyncio
    async def test_stale_expiry_revision_does_not_evict_recent_session(
        self,
        monkeypatch,
    ):
        sessionmgr = get_session_module()
        manager = make_manager()
        manager.ap.instance_config.data['system'] = {
            'session_retention': {
                'max_entries': 10,
                'max_entries_per_workspace': 10,
                'idle_ttl_seconds': 1,
            }
        }
        clock = [0.0]
        monkeypatch.setattr(sessionmgr.time, 'monotonic', lambda: clock[0])
        first_query = scoped_query()
        first_query.launcher_id = 'first'
        first = await manager.get_session(first_query)

        clock[0] = 0.5
        assert await manager.get_session(first_query) is first

        clock[0] = 1.25
        second_query = scoped_query()
        second_query.launcher_id = 'second'
        await manager.get_session(second_query)
        assert first in manager.session_list

        clock[0] = 2.0
        third_query = scoped_query()
        third_query.launcher_id = 'third'
        await manager.get_session(third_query)
        assert first not in manager.session_list

    @pytest.mark.asyncio
    async def test_access_revision_heap_stays_bounded(self):
        manager = make_manager()
        query = scoped_query()
        await manager.get_session(query)

        for _ in range(1000):
            await manager.get_session(query)

        assert len(manager._session_expiry_heap) <= 64

    def test_trim_conversation_drops_retained_binary_payloads(self):
        manager = make_manager()
        conversation = provider_session.Conversation(
            prompt=provider_prompt.Prompt(name='test', messages=[]),
            messages=[
                provider_message.Message(
                    role='user',
                    content=[
                        provider_message.ContentElement.from_text('hello'),
                        provider_message.ContentElement.from_image_base64('x' * 1000000),
                        provider_message.ContentElement.from_file_base64(
                            'y' * 1000000,
                            'large.bin',
                        ),
                    ],
                )
            ],
            pipeline_uuid='pipeline-1',
            bot_uuid=TEST_BOT_UUID,
        )

        manager.trim_conversation_messages(conversation, max_rounds=10)

        content = conversation.messages[0].content
        assert content[1].image_base64 is None
        assert content[2].file_base64 is None


@pytest.mark.asyncio
async def test_scheduling_never_reads_storage_and_reset_does_not_bypass_an_occupied_slot(reset_generation):
    manager = make_manager(concurrency=1)
    manager.ap.persistence_mgr = SimpleNamespace(get_db_engine=lambda: None)
    query = scoped_query()
    selected = manager.get_scheduling_session(query)
    await selected._semaphore.acquire()
    assert manager.get_scheduling_session(query) is selected
    assert manager.get_scheduling_session(scoped_query(workspace_uuid='other')) is not selected
    reset_generation.assert_not_awaited()

    # A reset may have committed while this request waited for the global slot.
    reset_generation.return_value = 'reset-during-admission'
    current = await manager.get_session(query)
    reset_generation.assert_awaited_once()
    assert current is not selected
    assert manager.get_scheduling_session(query) is current
    assert current._semaphore is selected._semaphore
    assert current._semaphore.locked()
    selected._semaphore.release()
    assert not current._semaphore.locked()


@pytest.mark.asyncio
async def test_reset_generation_replaces_cached_session(reset_generation):
    manager = make_manager()
    manager.ap.persistence_mgr = SimpleNamespace(get_db_engine=lambda: None)
    query = scoped_query()
    previous = await manager.get_session(query)
    conversation = await manager.get_conversation(query, previous, [], 'pipeline-1', query.bot_uuid)
    conversation.messages.append(provider_message.Message(role='user', content='before reset'))
    assert await manager.get_session(query) is previous
    reset_generation.return_value = 'new-context'
    fresh = await manager.get_session(query)
    assert fresh is not previous
    assert not fresh.conversations
    assert await manager.get_session(query) is fresh
