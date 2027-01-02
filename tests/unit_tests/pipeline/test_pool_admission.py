"""An invalid message must not displace a valid one in a saturated query pool."""

import asyncio

import pytest
from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes
from pydantic import ValidationError

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.pipeline.pool import QueryPool
from tests.factories.message import friend_message_event, text_chain


@pytest.mark.parametrize('incoming_workspace', ['alpha', 'beta'], ids=['workspace-limit', 'global-limit'])
async def test_stale_message_rejection_preserves_queued_work(incoming_workspace):
    pool = QueryPool(max_queries=1, max_queries_per_workspace=1)
    original = ExecutionContext(instance_uuid='instance', workspace_uuid='alpha', placement_generation=2)
    incoming = ExecutionContext(instance_uuid='instance', workspace_uuid=incoming_workspace, placement_generation=2)

    async def submit(context, generation):
        chain = text_chain('hello')
        event = friend_message_event(chain)
        event.placement_generation = generation
        return await pool.add_query(
            bot_uuid='bot',
            launcher_type=LauncherTypes.PERSON,
            launcher_id=12345,
            sender_id=12345,
            message_event=event,
            message_chain=chain,
            adapter=None,
            execution_context=context,
        )

    queued = await submit(original, 2)
    completed = queued._completion_event = asyncio.Event()
    with pytest.raises(ValidationError, match='placement_generation'):
        await submit(incoming, 1)

    assert not completed.is_set()
    assert await pool.require_query('alpha', queued.query_uuid) is queued
    assert await pool.get_query_by_legacy_id('alpha', queued.query_id) is queued
    assert pool.get_query_count(original) == 1
    assert pool.get_dropped_query_count(original) == 0
    async with pool:
        assert pool.queries == [queued]
        pool.mark_query_running_locked(queued)
    assert await pool.remove_query(queued)
    assert completed.is_set()
    assert (await submit(incoming, 2)).query_id == 1
