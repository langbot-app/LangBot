"""
QueryPool unit tests
"""

import asyncio

import pytest

import langbot_plugin.api.entities.builtin.provider.session as provider_session
import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
import langbot_plugin.api.definition.abstract.platform.event_logger as abstract_platform_logger

from langbot.pkg.pipeline.pool import ExecutionContextMismatchError, QueryPool, QueryPoolCapacityError
from langbot.pkg.api.http.context import ExecutionContext
from tests.factories.message import friend_message_event, text_chain


class DummyEventLogger(abstract_platform_logger.AbstractEventLogger):
    async def info(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def debug(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def warning(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def error(self, text, images=None, message_session_id=None, no_throw=True):
        pass


class DummyAdapter(abstract_platform_adapter.AbstractMessagePlatformAdapter):
    async def send_message(self, target_type, target_id, message):
        pass

    async def reply_message(self, message_source, message, quote_origin=False):
        pass

    def register_listener(self, event_type, callback):
        pass

    def unregister_listener(self, event_type, callback):
        pass

    async def run_async(self):
        pass

    async def kill(self):
        return True


@pytest.mark.asyncio
async def test_add_query_returns_created_query_and_preserves_side_effects(
    sample_message_chain,
    sample_message_event,
):
    """add_query returns the created Query while keeping pool/cache updates."""
    query_pool = QueryPool()
    adapter = DummyAdapter(config={}, logger=DummyEventLogger())

    query = await query_pool.add_query(
        bot_uuid='test-bot-uuid',
        launcher_type=provider_session.LauncherTypes.PERSON,
        launcher_id=12345,
        sender_id=67890,
        message_event=sample_message_event,
        message_chain=sample_message_chain,
        adapter=adapter,
        pipeline_uuid='test-pipeline-uuid',
        routed_by_rule=True,
        execution_context=ExecutionContext(
            instance_uuid='test-instance-uuid',
            workspace_uuid='test-workspace-uuid',
            placement_generation=1,
        ),
    )

    assert query is query_pool.queries[0]
    assert query_pool.cached_queries[('test-workspace-uuid', query.query_uuid)] is query
    assert query_pool.query_id_counter == 1
    assert query.query_id == 0
    assert query.bot_uuid == 'test-bot-uuid'
    assert query.pipeline_uuid == 'test-pipeline-uuid'
    assert query.workspace_uuid == 'test-workspace-uuid'
    assert query.variables == {'_routed_by_rule': True}


async def _add(pool, workspace, *, enqueue=True):
    chain = text_chain('hello')
    return await pool.add_query(
        bot_uuid='bot',
        launcher_type=provider_session.LauncherTypes.PERSON,
        launcher_id=1,
        sender_id=1,
        message_event=friend_message_event(chain),
        message_chain=chain,
        adapter=None,
        execution_context=ExecutionContext(instance_uuid='instance', workspace_uuid=workspace, placement_generation=1),
        enqueue=enqueue,
    )


@pytest.mark.asyncio
async def test_capacity_uses_enqueue_order_for_workspace_then_global_eviction():
    pool = QueryPool(max_queries=5, max_queries_per_workspace=3)
    global_oldest = await _add(pool, 'other')
    deferred = await _add(pool, 'busy', enqueue=False)
    workspace_oldest = await _add(pool, 'busy')
    running = await _add(pool, 'busy')
    async with pool:
        pool.mark_query_running_locked(running)
    other = await _add(pool, 'other')
    await pool.enqueue_registered(deferred)
    for query in (global_oldest, workspace_oldest, running):
        query._completion_event = asyncio.Event()

    replacement = await _add(pool, 'busy')
    assert pool.queries == [global_oldest, other, deferred, replacement]
    assert workspace_oldest._completion_event.is_set()
    assert not global_oldest._completion_event.is_set()

    newcomer = await _add(pool, 'new')
    assert pool.queries == [other, deferred, replacement, newcomer]
    assert global_oldest._completion_event.is_set()
    assert not running._completion_event.is_set()
    for dropped in (workspace_oldest, global_oldest):
        assert await pool.get_query(dropped.workspace_uuid, dropped.query_uuid) is None
        assert await pool.get_query_by_legacy_id(dropped.workspace_uuid, dropped.query_id) is None
        assert pool.get_dropped_query_count(dropped._execution_context) == 1
    for kept in (running, other, deferred, replacement, newcomer):
        assert await pool.get_query(kept.workspace_uuid, kept.query_uuid) is kept
        assert await pool.get_query_by_legacy_id(kept.workspace_uuid, kept.query_id) is kept
    assert pool.active_query_count_by_workspace == {'busy': 3, 'other': 1, 'new': 1}


@pytest.mark.asyncio
async def test_workspace_with_only_registered_work_cannot_evict_another_workspace():
    pool = QueryPool(max_queries=2, max_queries_per_workspace=1)
    queued = await _add(pool, 'other')
    registered = await _add(pool, 'busy', enqueue=False)

    with pytest.raises(QueryPoolCapacityError, match='Workspace query capacity'):
        await _add(pool, 'busy')
    assert pool.queries == [queued]
    assert await pool.require_query('busy', registered.query_uuid) is registered
    assert pool.get_dropped_query_count(queued._execution_context) == 0
    assert pool.get_query_count(registered._execution_context) == 1


@pytest.mark.asyncio
async def test_capacity_checks_queued_context_before_discarding():
    pool = QueryPool(max_queries=2, max_queries_per_workspace=1)
    first = await _add(pool, 'other')
    target = await _add(pool, 'busy')
    first.bot_uuid = 'different-bot'

    with pytest.raises(ExecutionContextMismatchError, match='bot_uuid'):
        await _add(pool, 'busy')
    assert pool.queries == [first, target]
    assert await pool.require_query('busy', target.query_uuid) is target
    assert pool.get_dropped_query_count(target._execution_context) == 0


@pytest.mark.asyncio
async def test_cancelled_admission_leaves_capacity_for_remaining_waiters():
    pool = QueryPool(max_queries=1, max_queries_per_workspace=1)
    initial = await _add(pool, 'busy')
    ready = [asyncio.Event() for _ in range(3)]

    async def admit(started):
        started.set()
        return await _add(pool, 'busy')

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        async with pool:
            first, cancelled, last = [tasks.create_task(admit(event)) for event in ready]
            for event in ready:
                await event.wait()
            cancelled.cancel()

    assert cancelled.cancelled()
    assert (first.result().query_id, last.result().query_id) == (1, 2)
    assert pool.queries == [last.result()]
    assert pool.active_query_count_by_workspace == {'busy': 1}
    assert pool.get_query_count(initial._execution_context) == 3
    assert pool.get_dropped_query_count(initial._execution_context) == 2
    assert await pool.get_query_by_legacy_id('busy', 1) is None
    assert await pool.get_query_by_legacy_id('busy', 2) is last.result()
