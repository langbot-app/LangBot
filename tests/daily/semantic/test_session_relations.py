"""Metamorphic checks for the same recorded conversation seen through different delivery paths."""

from collections import Counter
from contextlib import asynccontextmanager
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.entity.persistence import monitoring as models
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.event_log import EventLog
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.persistence.session_summary_backfill import SessionSummaryBackfill
from langbot.pkg.workflow.operations import history
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage
from tests.daily.semantic.test_session_summaries import CHAT, ROUTE, _ingress, _monitor

pytestmark = pytest.mark.daily_semantic


async def _group_view(group, senders, limit, *, split):
    launcher = f'group_{group}'
    async with _monitor() as service:
        for i, sender in enumerate(senders):
            session = f'groupmember_{len(group)}_{group}_{sender}' if split else launcher
            await service.record_message(
                CHAT, **ROUTE, session_id=session, user_id=sender, user_name=sender, message_content=f'turn-{i}'
            )
        # A similarly named group must not displace a real turn from the limited window.
        other = group.replace('%', 'x').replace('_', 'x')
        await service.record_message(
            CHAT, **ROUTE, session_id=f'groupmember_{len(other)}_{other}_bob', message_content='elsewhere'
        )
        rows, total = await service.get_sessions(CHAT, launcher_id=group)
        assert total == len(rows) == (len(set(senders)) if split else 1)
        page = await service.get_session_candidates(CHAT, types=['group'], q=launcher)
        assert page['total'] == 1
        [candidate] = page['candidates']
        runtime = SimpleNamespace(execution_context=CHAT, session_id=launcher)
        async with service.ap.persistence_mgr.tenant_uow(CHAT.workspace_uuid):
            transcript = await history({'scope': 'group', 'limit': limit}, service.ap, runtime)
        return (
            sum(r['message_count'] for r in rows),
            candidate['session'],
            candidate['message_count'],
            candidate['last_sender_name'],
            transcript['text'],
        )


@pytest.mark.contract('semantic_metamorphic_session_partition')
@semantic_examples
@given(
    group=st.sampled_from(['ops_01', 'a%b', '项目_📦', '1%_2']),
    extra=st.lists(st.sampled_from(['alice', 'bob', 'sam_3']), max_size=4),
    limit=st.integers(1, 6),
)
@example(group='1%_2', extra=['alice', 'sam_3'], limit=2)
async def test_member_partition_preserves_the_group_picker_and_workflow_history(group, extra, limit):
    senders = ['alice', 'bob', *extra]
    shared = await _group_view(group, senders, limit, split=False)
    members = await _group_view(group, senders, limit, split=True)
    size = len(senders)
    expected = '\n'.join(f'{name}: turn-{i}' for i, name in list(enumerate(senders))[-limit:])
    assert shared == (size, f'group_{group}', size, senders[-1], expected)
    assert members == shared


@asynccontextmanager
async def _on_disk(path):
    async with storage(
        WorkspaceMetadata,
        EventLog,
        AgentRun,
        models.MonitoringMessage,
        models.MonitoringSession,
        models.MonitoringSessionReceipt,
        path=path,
    ) as manager:
        yield MonitoringService(SimpleNamespace(persistence_mgr=manager, logger=logging.getLogger(__name__)))


async def _lists(service):
    rows, total = await service.get_sessions(CHAT)
    assert total == len(rows)
    return rows, await service.get_session_candidates(CHAT)


@pytest.mark.contract('semantic_metamorphic_session_rebuild')
@semantic_examples
@given(
    replies=st.lists(st.booleans(), min_size=1, max_size=4),
    guests=st.integers(1, 4),
    batch=st.integers(1, 4),
)
@example(replies=[False, True], guests=2, batch=1)
async def test_reopening_a_partial_backfill_reproduces_the_live_lists(replies, guests, batch):
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'history.db'
        async with _on_disk(path) as service:
            for i, replied in enumerate(replies):
                event = f'in-{i}'
                await service.record_message(
                    CHAT, **ROUTE, session_id='person_a', user_id='a', message_content=event, event_id=event
                )
                await _ingress(service, event, 'person_a', 'a')
                if replied:
                    await service.record_message(
                        CHAT, **ROUTE, session_id='person_a', role='assistant', message_content='reply', event_id=event
                    )
            for i in range(guests):
                await _ingress(service, f'open-{i}', 'group_team', str(i), f'Guest {i}')
            live = await _lists(service)
            assert {row['session']: row['message_count'] for row in live[1]['candidates']} == {
                'person_a': len(replies) + sum(replies),
                'group_team': guests,
            }
            # Keep only the source history, as on an installation before summary migration.
            async with service.ap.persistence_mgr.get_db_engine().begin() as conn:
                await conn.execute(sa.delete(models.MonitoringSessionReceipt))
                await conn.execute(sa.delete(models.MonitoringSession))
            backfill = SessionSummaryBackfill(service._summary_session, 'sqlite')
            assert not await backfill.run_batch(CHAT.workspace_uuid, batch)

        async with _on_disk(path) as restarted:
            await restarted.initialize_session_summaries(CHAT.workspace_uuid)
            assert await _lists(restarted) == live


async def _credits(service, session):
    [row], total = await service.get_sessions(CHAT)
    assert total == 1 and row['session_id'] == session
    messages, count = await service.get_messages(CHAT, bot_ids=['desk'], session_ids=[session])
    assert len(messages) == count == row['message_count']
    return Counter((message['event_id'], message['role']) for message in messages)


@pytest.mark.contract('semantic_metamorphic_session_replay')
@semantic_examples
@given(
    repeats=st.lists(st.sampled_from(['open', 'linked']), min_size=1, max_size=4),
    late=st.booleans(),
    answers=st.integers(1, 3),
)
@example(repeats=['linked', 'open', 'linked'], late=True, answers=2)
async def test_replays_preserve_credits_but_another_message_with_the_same_event_adds_one(repeats, late, answers):
    session = 'group_sales#east'
    async with _monitor(AgentRun) as service:
        for event in ('linked', 'open'):
            await _ingress(service, event, session)
        question = dict(session_id=session, message_content='Hello')
        key = await service.record_message(CHAT, **ROUTE, **question, event_id=None if late else 'linked')
        await service.link_execution_message(CHAT, key, 'run', 'linked')
        for _ in range(answers):
            await service.record_message(
                CHAT, **ROUTE, session_id=session, role='assistant', message_content='Reply', event_id='open'
            )
        baseline = await _credits(service, session)
        assert baseline == {('linked', 'user'): 1, ('open', 'user'): 1, ('open', 'assistant'): answers}
        for event in repeats:
            await _ingress(service, event, session)
            await service.link_execution_message(CHAT, key, 'run', 'linked')
        assert await _credits(service, session) == baseline
        await service.record_message(CHAT, **ROUTE, **question, event_id='linked')
        assert await _credits(service, session) == baseline + Counter({('linked', 'user'): 1})
