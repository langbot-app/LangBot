"""A replay requested with /retry must survive the previous turn's shutdown."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.agent.runner.transcript_store import TranscriptStore
from langbot.pkg.command import builtin
from langbot.pkg.message_policy.manager import MessagePolicyManager
from langbot.pkg.pipeline.controller import Controller
from langbot.pkg.pipeline.pool import QueryPool, QueryPoolCapacityError
from tests.unit_tests.agent import test_steering_persistence as steering
from tests.unit_tests.agent.test_orchestrator_integration import TEST_CONTEXT, make_query


ingress = steering.ingress


@pytest.fixture
async def retry_chat(ingress):
    # The reply is already in history but the previous run has not unregistered yet.
    ingress.orchestrator.interaction_manager.waiting_run_ids = set
    ap = ingress.orchestrator.ap
    query = make_query()
    pipeline = SimpleNamespace(
        pipeline_entity=SimpleNamespace(config=query.pipeline_config),
        bound_plugins=query.variables['_pipeline_bound_plugins'],
        bound_mcp_servers=[],
    )
    ap.instance_config = SimpleNamespace(data={'concurrency': {'pipeline': 1}})
    ap.pipeline_mgr = SimpleNamespace(get_pipeline_by_uuid=AsyncMock(return_value=pipeline))
    ap.sess_mgr = SimpleNamespace(get_session=AsyncMock(return_value=query.session))
    ap.message_policy_mgr = MessagePolicyManager(ap)
    ap.runner_registry = ingress.orchestrator.registry
    ap.agent_run_orchestrator = ingress.orchestrator
    ap.query_pool = QueryPool()
    bot = SimpleNamespace(ap=ap, execution_context=TEST_CONTEXT, bot_entity=SimpleNamespace(command_settings={}))
    event = SimpleNamespace(
        _selected_route={'target_type': 'pipeline', 'target_uuid': query.pipeline_uuid, 'id': 'chat'},
    )
    history = TranscriptStore(ap.persistence_mgr.get_db_engine())
    for role, content in [('user', 'second turn'), ('assistant', 'second reply')]:
        await history.append_transcript(
            None,
            role,
            ingress.event.conversation_id,
            role,
            bot_id=query.bot_uuid,
            workspace_id=TEST_CONTEXT.workspace_uuid,
            content=content,
        )

    async def retry():
        return await builtin.execute_builtin(bot, event, None, 'retry', 'retry', query, query.session, False)

    return ap, event, query, history, retry


@pytest.mark.asyncio
@pytest.mark.parametrize('standalone', [False, True])
async def test_retry_queues_a_new_turn_while_previous_reply_is_closing(ingress, retry_chat, standalone):
    ap, event, query, _, run_retry = retry_chat
    event._langbot_standalone_turn = standalone
    result = await run_retry()
    assert result == 'Regenerating reply'
    (retry,) = ap.query_pool.queries
    assert str(retry.message_chain) == 'second turn'
    controller = Controller(ap)
    assert await controller._try_claim_steering_before_session_slot(retry) is False
    assert not ap.logger.warnings
    assert await ingress.pull(False) == []

    # The same text sent as a normal follow-up can still steer the active run.
    follow_up = await ap.query_pool.add_query(
        bot_uuid=query.bot_uuid,
        launcher_type=query.launcher_type,
        launcher_id=query.launcher_id,
        sender_id=query.sender_id,
        message_event=retry.message_event,
        message_chain=retry.message_chain,
        adapter=None,
        pipeline_uuid=query.pipeline_uuid,
        routed_by_rule=True,
        execution_context=TEST_CONTEXT,
        route_id='chat',
    )
    assert await controller._try_claim_steering_before_session_slot(follow_up) is True


@pytest.mark.asyncio
@pytest.mark.parametrize('workspace', [TEST_CONTEXT.workspace_uuid, 'other-workspace'])
@pytest.mark.parametrize('queued', [True, False])
async def test_admission_failure_leaves_the_same_turn_available_for_retry(ingress, retry_chat, workspace, queued):
    ap, _, _, history, retry = retry_chat
    query = make_query()
    ap.query_pool = pool = QueryPool(max_queries=1, max_queries_per_workspace=1)
    existing = await pool.add_query(
        bot_uuid=query.bot_uuid,
        launcher_type=query.launcher_type,
        launcher_id=query.launcher_id,
        sender_id=query.sender_id,
        message_event=query.message_event,
        message_chain=query.message_chain,
        adapter=None,
        pipeline_uuid=query.pipeline_uuid,
        execution_context=replace(TEST_CONTEXT, workspace_uuid=workspace),
        enqueue=queued,
    )

    async def transcript():
        rows, *_ = await history.page_transcript(ingress.event.conversation_id)
        return [(row['transcript_id'], row['content']) for row in rows]

    before = await transcript()
    assert len(before) == 2
    with pytest.raises(QueryPoolCapacityError):
        await retry()
    assert await transcript() == before
    assert pool.queries == ([existing] if queued else [])
    assert await pool.remove_query(existing)
    assert await retry() == 'Regenerating reply'
    (replay,) = pool.queries
    assert str(replay.message_chain) == 'second turn'
    assert not await transcript()


@pytest.mark.asyncio
async def test_retry_does_not_consume_a_newer_turn_or_leak_capacity(ingress, retry_chat, monkeypatch):
    ap, _, query, history, retry = retry_chat
    register = ap.query_pool.add_query

    async def interleave(**kwargs):
        reserved = await register(**kwargs)
        assert not ap.query_pool.queries
        for role, text in [('user', 'second turn'), ('assistant', 'different reply')]:
            await history.append_transcript(
                None, 'later', ingress.event.conversation_id, role, query.bot_uuid, TEST_CONTEXT.workspace_uuid, text
            )
        return reserved

    monkeypatch.setattr(ap.query_pool, 'add_query', interleave)
    assert await retry() == 'This processor does not support this command'
    messages = await history.get_legacy_provider_messages(ingress.event.conversation_id)
    assert [m.content for m in messages] == ['second turn', 'second reply', 'second turn', 'different reply']
    assert not ap.query_pool.queries and not ap.query_pool.cached_queries


@pytest.mark.asyncio
async def test_failed_retry_write_releases_the_reserved_slot(retry_chat, monkeypatch):
    ap, _, _, _, retry = retry_chat
    monkeypatch.setattr(TranscriptStore, 'pop_last_turn', AsyncMock(side_effect=RuntimeError('write failed')))
    with pytest.raises(RuntimeError, match='write failed'):
        await retry()
    assert not ap.query_pool.cached_queries and not ap.query_pool.queries
    assert not ap.query_pool.active_query_count_by_workspace


@pytest.mark.asyncio
async def test_cancelling_retry_after_commit_still_publishes_it_once(retry_chat, monkeypatch):
    ap, _, _, _, retry = retry_chat
    enqueue = ap.query_pool.enqueue_registered
    committed, resume = asyncio.Event(), asyncio.Event()

    async def paused(reserved):
        committed.set()
        await resume.wait()
        await enqueue(reserved)

    monkeypatch.setattr(ap.query_pool, 'enqueue_registered', paused)
    task = asyncio.create_task(retry())
    try:
        await asyncio.wait_for(committed.wait(), 5)
        task.cancel()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    (replay,) = ap.query_pool.queries
    assert str(replay.message_chain) == 'second turn'
