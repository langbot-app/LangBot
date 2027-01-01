"""Query lifecycle as seen by message producers, schedulers and waiting callers."""

import asyncio
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest
from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.pipeline.pool import (
    ExecutionContextMismatchError,
    ExecutionContextRequiredError,
    QueryNotFoundError,
    QueryPool,
    QueryPoolCapacityError,
    get_query_execution_context,
)
from tests.factories.message import friend_message_event, text_chain

pytestmark = pytest.mark.asyncio

SCOPE = ExecutionContext(instance_uuid='instance', workspace_uuid='alpha', placement_generation=1)
OTHER = replace(SCOPE, workspace_uuid='beta')


async def _add(pool, scope=SCOPE, **options):
    chain = text_chain('hello')
    return await pool.add_query(
        bot_uuid='bot',
        launcher_type=LauncherTypes.PERSON,
        launcher_id=12345,
        sender_id=12345,
        message_event=friend_message_event(chain),
        message_chain=chain,
        adapter=None,
        execution_context=scope,
        **options,
    )


async def test_singleton_routes_reach_the_scheduler_with_distinct_ids_and_controls():
    pool = QueryPool(singleton_context_resolver=lambda: SCOPE)
    marker = {'interaction_id': 'form-1'}
    routed = await _add(
        pool, None, pipeline_uuid='pipeline', routed_by_rule=True, route_id='support', variables={'test_marker': marker}
    )
    direct = await _add(pool, None)

    assert [q.query_id for q in pool.queries] == [0, 1]
    assert routed.pipeline_uuid == 'pipeline'
    assert routed.variables['_routed_by_rule'] is True
    assert routed.variables['_message_route_id'] == 'support'
    assert routed.variables['test_marker'] == marker
    assert direct.variables['_routed_by_rule'] is False
    assert '_message_route_id' not in direct.variables and 'test_marker' not in direct.variables
    for query in (routed, direct):
        uuid.UUID(query.query_uuid)
        assert await pool.require_query('alpha', query.query_uuid) is query
        assert await pool.get_query_by_legacy_id('alpha', query.query_id) is query


async def test_only_trusted_matching_contexts_can_submit_work():
    pool = QueryPool()
    with pytest.raises(ExecutionContextRequiredError):
        await _add(pool, None)
    with pytest.raises(ExecutionContextMismatchError):
        await _add(pool, replace(SCOPE, bot_uuid='another-bot'))

    query = await _add(pool)
    assert pool.get_query_count(SCOPE) == 1
    assert get_query_execution_context(query) == replace(SCOPE, bot_uuid='bot', query_uuid=query.query_uuid)
    with pytest.raises(ExecutionContextRequiredError):
        get_query_execution_context(SimpleNamespace(**query.model_dump()))


async def test_same_opaque_id_across_workspaces_keeps_lookup_and_removal_scoped(monkeypatch):
    fixed_id = uuid.uuid4()
    monkeypatch.setattr(uuid, 'uuid4', lambda: fixed_id)
    pool = QueryPool()
    first = await _add(pool)
    assert await pool.get_query('beta', first.query_uuid) is None
    assert await pool.get_query_by_legacy_id('beta', first.query_id) is None
    with pytest.raises(QueryNotFoundError):
        await pool.require_query('beta', first.query_uuid)

    second = await _add(pool, OTHER)
    assert first.query_uuid == second.query_uuid
    assert await pool.require_query('alpha', first.query_uuid) is first
    assert await pool.remove_query(first) is True
    assert await pool.remove_query(first) is False
    assert await pool.get_query('alpha', first.query_uuid) is None
    assert await pool.get_query_by_legacy_id('alpha', first.query_id) is None
    assert await pool.require_query('beta', second.query_uuid) is second
    assert await pool.get_query_by_legacy_id('beta', second.query_id) is second
    assert pool.queries == [second]


async def test_waiting_scheduler_claims_work_and_releases_capacity_only_on_completion():
    pool = QueryPool(max_queries=1, max_queries_per_workspace=1)
    waiting = asyncio.Event()

    async def schedule():
        async with pool:
            waiting.set()
            await pool.condition.wait_for(lambda: pool.queries)
            query = pool.queries[0]
            pool.mark_query_running_locked(query)
            return query

    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        scheduler = tasks.create_task(schedule())
        await waiting.wait()
        running = await _add(pool)
    assert scheduler.result() is running
    assert not pool.queries

    completed = running._completion_event = asyncio.Event()
    for scope in (SCOPE, OTHER):
        with pytest.raises(QueryPoolCapacityError):
            await _add(pool, scope)
    assert await pool.require_query('alpha', running.query_uuid) is running
    assert await pool.get_query_by_legacy_id('alpha', running.query_id) is running
    assert not completed.is_set()
    assert await pool.remove_query(running)
    assert completed.is_set()
    assert (await _add(pool)).query_id == 1


async def test_retry_reservation_cannot_displace_queued_work_or_run_before_handoff():
    pool = QueryPool(max_queries=2, max_queries_per_workspace=2)
    first = await _add(pool)
    second = await _add(pool)
    with pytest.raises(QueryPoolCapacityError):
        await _add(pool, enqueue=False, allow_eviction=False)
    assert pool.queries == [first, second]
    assert pool.get_dropped_query_count(SCOPE) == 0

    replacement = await _add(pool)
    assert await pool.get_query('alpha', first.query_uuid) is None
    assert pool.queries == [second, replacement]
    assert pool.get_dropped_query_count(SCOPE) == 1
    await pool.remove_query(second)
    retry = await _add(pool, enqueue=False, allow_eviction=False)
    assert pool.queries == [replacement]
    await pool.enqueue_registered(retry)
    assert pool.queries == [replacement, retry]


async def test_query_totals_follow_workspace_placement_changes():
    pool = QueryPool()
    next_generation = replace(SCOPE, placement_generation=2)
    for scope in (SCOPE, SCOPE, OTHER):
        await _add(pool, scope)
    assert pool.get_query_count(SCOPE) == 2
    assert pool.get_query_count(next_generation) == 0

    await _add(pool, next_generation)
    assert pool.get_query_count(SCOPE) == 0
    assert pool.get_query_count(next_generation) == 1
    assert pool.get_query_count(OTHER) == 1


async def test_only_recent_inactive_workspace_totals_are_retained():
    pool = QueryPool(max_queries=2, max_queries_per_workspace=1)
    scopes = (SCOPE, OTHER, replace(SCOPE, workspace_uuid='gamma'))
    for scope in scopes:
        query = await _add(pool, scope)
        await pool.remove_query(query)
    assert [pool.get_query_count(scope) for scope in scopes] == [0, 1, 1]
