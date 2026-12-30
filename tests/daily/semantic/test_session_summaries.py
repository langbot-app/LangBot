"""Follow platform ingress and pipeline receipts into conversation lists and the chat picker."""

from contextlib import asynccontextmanager
import datetime as dt
import logging
from types import SimpleNamespace
from unittest.mock import patch

from hypothesis import example, given, strategies as st
import pytest

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.agent.runner import event_log_store
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.entity.persistence import monitoring as models
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.event_log import EventLog
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.workflow import WorkflowExecution, WorkflowExecutionStep, WorkflowMemory
from langbot.pkg.pipeline.monitoring_helper import MonitoringHelper
from langbot.pkg.utils import execution_lease
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage

pytestmark = pytest.mark.daily_semantic
CHAT = ExecutionContext(instance_uuid='local', workspace_uuid='studio', placement_generation=1, bot_uuid='desk')
ROUTE = dict(bot_id='desk', bot_name='Desk', pipeline_id='support', pipeline_name='Support')


@asynccontextmanager
async def _monitor(*extra):
    async with storage(
        WorkspaceMetadata,
        EventLog,
        models.MonitoringMessage,
        models.MonitoringSession,
        models.MonitoringSessionReceipt,
        *extra,
    ) as manager:
        app = SimpleNamespace(persistence_mgr=manager, logger=logging.getLogger(__name__))
        app.monitoring_service = MonitoringService(app)
        yield app.monitoring_service


async def _ingress(service, event, conversation, actor=None, name=None, route='inbox'):
    await service.record_ingress_event(
        CHAT,
        event_id=event,
        event_type='message.received',
        bot_id='desk',
        bot_name='Entry',
        platform='chat',
        payload={'message_text': event},
        conversation_id=conversation,
        actor_id=actor,
        actor_name=name,
        routes=[{'target_type': 'pipeline', 'target_uuid': route}],
    )


@pytest.mark.contract('semantic_monitoring_session_receipts')
@semantic_examples
@given(
    group=st.sampled_from(['office', 'a_b', '甲📦', 'case%2']),
    turns=st.lists(st.tuples(st.integers(1, 3), st.booleans(), st.booleans()), min_size=1, max_size=4),
    page_size=st.integers(1, 3),
)
@example(group='a_b', turns=[(1, True, True), (2, False, True), (1, True, False)], page_size=1)
async def test_replayed_inputs_and_late_links_agree_with_group_history_and_picker(group, turns, page_size):
    async with _monitor(AgentRun, ExecutionLeaseScope) as service:
        counts = {}
        # A new SQLite database needs its own execution lease registration.
        with (
            patch.object(execution_lease, '_scope_written_at', {}),
            patch.object(execution_lease, '_scope_used_at', {}),
        ):
            for index, (sender, ingress_first, replied) in enumerate(turns):
                event = f'in-{index}'
                if ingress_first:
                    await _ingress(service, event, f'group_{group}')
                query = SimpleNamespace(
                    _execution_context=CHAT,
                    launcher_type='group',
                    launcher_id=group,
                    sender_id=sender,
                    message_chain='Question',
                    resp_message_chain=['Answer'],
                    variables={'sender_name': f'User {sender}'},
                )
                key = await MonitoringHelper.record_query_start(service.ap, query, **ROUTE)
                assert key
                query.variables['_monitoring_message_id'] = key
                if replied:
                    await MonitoringHelper.record_query_response(service.ap, query, **ROUTE)
                await MonitoringHelper.finish_query(service.ap, query, key, 'success' if replied else 'error')
                await service.link_execution_message(CHAT, key, 'run-' + event, event)
                await _ingress(service, event, f'group_{group}', str(sender), 'Replay')
                await service.link_execution_message(CHAT, key, 'run-' + event, event)
                member = f'groupmember_{len(group)}_{group}_{sender}'
                counts[member] = counts.get(member, 0) + 1 + int(replied)

        listed = []
        for offset in range(0, len(counts), page_size):
            rows, total = await service.get_sessions(CHAT, launcher_id=group, offset=offset, limit=page_size)
            assert total == len(counts)
            listed.extend(rows)
        assert len(listed) == len(counts)
        assert {r['session_id']: r['message_count'] for r in listed} == counts
        assert all(r['pipeline_id'] == 'support' for r in listed)
        history, total = await service.get_messages(CHAT, bot_ids=['desk'], session_ids=[*counts, f'group_{group}'])
        assert total == len(history) == sum(counts.values())
        assert sum(row['role'] == 'assistant' for row in history) == sum(turn[2] for turn in turns)
        assert sum(row['status'] == 'error' for row in history) == sum(not turn[2] for turn in turns)
        picker = await service.get_session_candidates(CHAT, types=['group'], q=f'User {turns[0][0]}')
        [candidate] = picker['candidates']
        assert (candidate['id'], candidate['message_count']) == (group, total)


@pytest.mark.contract('semantic_monitoring_session_search')
@semantic_examples
@given(
    punctuation=st.sampled_from(['_', '%', '\\', '/', '-']),
    by_name=st.booleans(),
    linked=st.booleans(),
    suffix=st.integers(0, 999),
)
@example(punctuation='_', by_name=True, linked=True, suffix=7)
@example(punctuation='%', by_name=False, linked=False, suffix=2)
async def test_literal_sender_search_agrees_in_monitoring_and_the_chat_picker(punctuation, by_name, linked, suffix):
    async with _monitor() as service:
        for index, middle in enumerate([punctuation, 'X', '']):
            label = f'case{middle}id{suffix}'
            actor, name = (f'sender{index}', label) if by_name else (label, f'User {index}')
            conversation = f'person_{actor}'
            event = f'entry-{index}'
            await _ingress(service, event, conversation, actor, name)
            if linked:
                message = await service.record_message(
                    CHAT, **ROUTE, session_id=conversation, user_id=actor, user_name=name, message_content='Hello'
                )
                await service.link_execution_message(CHAT, message, 'run-' + event, event)
        query = f' CASE{punctuation}ID{suffix} '
        expected = 'person_sender0' if by_name else f'person_case{punctuation}id{suffix}'
        picker = await service.get_session_candidates(CHAT, q=query, types=['person'], limit=1)
        assert picker['total'] == 1 and picker['candidates'][0]['session'] == expected
        rows, total = await service.get_sessions(CHAT, user_query=query, limit=1)
        assert total == 1
        assert [(row['session_id'], row['message_count']) for row in rows] == [(expected, 1)]
        assert await service.get_sessions(CHAT, user_query=query, limit=1, offset=1) == ([], 1)


@pytest.mark.contract('semantic_monitoring_session_retention')
@semantic_examples
@given(ages=st.lists(st.integers(2, 12), min_size=1, max_size=5), batch=st.integers(1, 4), replies=st.integers(1, 3))
@example(ages=[5, 2, 4, 2], batch=1, replies=2)
async def test_expired_ingress_survives_a_later_transfer_only_on_an_active_session(ages, batch, replies):
    async with _monitor(
        models.MonitoringLLMCall,
        models.MonitoringToolCall,
        models.MonitoringEmbeddingCall,
        models.MonitoringError,
        models.MonitoringFeedback,
        WorkflowExecutionStep,
        WorkflowExecution,
        WorkflowMemory,
    ) as service:
        today = dt.datetime.now(dt.timezone.utc)
        active = 'group_7#east'
        for i, age in enumerate(ages):
            with patch.object(event_log_store, '_utc_now', return_value=today - dt.timedelta(days=age)):
                await _ingress(service, f'old-{i}', active, str(i), f'Guest {i}', f'desk-{i}')
                await _ingress(service, f'idle-{i}', 'group_7#west')
        await _ingress(service, 'open', active, 'current', 'Current')
        for _ in range(replies):
            await service.record_message(
                CHAT, **ROUTE, message_content='Answer', session_id=active, role='assistant', event_id='open'
            )
        [before], _ = await service.get_sessions(CHAT, pipeline_ids=['inbox'], user_query='Current')
        assert before['message_count'] == len(ages) + replies + 1
        removed = 0
        for _ in range(2 * len(ages) + 1):
            result = await service.cleanup_expired_records(CHAT, 1, batch_size=batch, max_batches_per_table=1)
            deleted = result['monitoring_session_receipts']
            assert 0 <= deleted <= batch
            removed += deleted
            if not deleted:
                break
        assert removed == 2 * len(ages)
        message = await service.record_message(CHAT, **ROUTE, message_content='Question', session_id='group_7#north')
        await service.link_execution_message(CHAT, message, 'reply', 'open')
        rows, total = await service.get_sessions(CHAT)
        assert total == 2
        assert {row['session_id']: row['message_count'] for row in rows} == {
            active: len(ages) + replies,
            'group_7#north': 1,
        }
        # Later timestamps win. At equal times the higher source key wins.
        winner = max(range(len(ages)), key=lambda i: (-ages[i], i))
        [restored], _ = await service.get_sessions(CHAT, pipeline_ids=[f'desk-{winner}'])
        assert (restored['user_id'], restored['user_name']) == (str(winner), f'Guest {winner}')
        assert (restored['start_time'], restored['last_activity']) == (before['start_time'], before['last_activity'])
        assert (await service.get_sessions(CHAT, user_query='Current'))[1] == 0
