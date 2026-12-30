"""A replay requested with /retry must survive the previous turn's shutdown."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.agent.runner.transcript_store import TranscriptStore
from langbot.pkg.command import builtin
from langbot.pkg.message_policy.manager import MessagePolicyManager
from langbot.pkg.pipeline.controller import Controller
from langbot.pkg.pipeline.pool import QueryPool
from tests.unit_tests.agent import test_steering_persistence as steering
from tests.unit_tests.agent.test_orchestrator_integration import TEST_CONTEXT, make_query


ingress = steering.ingress


@pytest.mark.asyncio
@pytest.mark.parametrize('standalone', [False, True])
async def test_retry_queues_a_new_turn_while_previous_reply_is_closing(ingress, standalone):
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
        _langbot_standalone_turn=standalone,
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

    result = await builtin.execute_builtin(bot, event, None, 'retry', 'retry', query, query.session, False)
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
