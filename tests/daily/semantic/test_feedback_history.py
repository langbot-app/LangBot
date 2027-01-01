"""Track platform ratings across execution completion, redelivery, rollback and retention."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
import datetime as dt
from types import SimpleNamespace
from unittest.mock import patch

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from langbot_plugin.api.entities.builtin.platform.events import FeedbackReceivedEvent
import pytest
import sqlalchemy as sa

from langbot.pkg.entity.persistence import monitoring as models
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.workflow import WorkflowExecution, WorkflowExecutionStep, WorkflowMemory
from langbot.pkg.platform.adapters.wecombot.adapter import WecomBotAdapter
from langbot.pkg.utils import execution_lease
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.test_session_summaries import CHAT, ROUTE, _monitor

pytestmark = pytest.mark.daily_semantic
USERS = ('007', '7')
OTHER = replace(CHAT, workspace_uuid='other')


@asynccontextmanager
async def _desk():
    async with _monitor(
        AgentRun,
        ExecutionLeaseScope,
        models.MonitoringLLMCall,
        models.MonitoringToolCall,
        models.MonitoringEmbeddingCall,
        models.MonitoringError,
        models.MonitoringFeedback,
        WorkflowExecutionStep,
        WorkflowExecution,
        WorkflowMemory,
    ) as service:
        with (
            patch.object(execution_lease, '_scope_written_at', {}),
            patch.object(execution_lease, '_scope_used_at', {}),
        ):
            sources = [
                await service.record_message(
                    CHAT, **ROUTE, session_id=f'person_{user}', user_id=user, message_content=user, status='pending'
                )
                for user in USERS
            ]
        yield service, sources


async def _callback(service, slot, vote, *, source=None, sparse=False):
    recorded = []

    async def receive(event, adapter):
        recorded.append(
            await service.record_feedback(
                CHAT,
                event.feedback_id,
                event.feedback_type,
                feedback_content=event.feedback_content,
                bot_id=CHAT.bot_uuid,
                session_id=event.session_id,
                message_id=event.message_id,
                stream_id=event.stream_id,
                user_id=event.user_id,
                platform=type(adapter).__name__,
            )
        )

    # Exercise the real callback converter and stream mapping without a network client.
    adapter = WecomBotAdapter.model_construct(listeners={FeedbackReceivedEvent: receive})
    session = SimpleNamespace(user_id=USERS[slot], msg_id='2', stream_id=f'live-{slot}')
    if source:
        query = SimpleNamespace(message_event=SimpleNamespace(source_platform_object=session))
        await adapter.on_monitoring_message_created(query, source)
    await adapter._handle_feedback(
        feedback_id=f'vote-{slot}',
        feedback_type=vote,
        feedback_content=f'choice-{vote}',
        session=None if sparse else session,
    )
    [receipt] = recorded
    return receipt


@dataclass(frozen=True)
class Rating:
    vote: int = 0
    linked: bool = False
    done: bool = False
    old: bool = False


@dataclass(frozen=True)
class Ratings:
    turns: tuple[Rating, ...] = (Rating(vote=1, old=True), Rating())
    previous: str = 'start'

    def enabled(self, size):
        for i, row in enumerate(self.turns):
            if not row.done:
                yield Step('finish', i)
            if not row.vote:
                yield Step('rate', i)
                continue
            if row.old:
                yield Step('expire', i)
            if not row.linked:
                yield Step('link', i)
            yield Step('reverse', i)
            yield Step('replay', i)
            yield Step('rollback', i)
            yield Step('cancel', i)

    def advance(self, step):
        action, slot = step
        turns = list(self.turns)
        row = turns[slot]
        if action == 'finish':
            turns[slot] = replace(row, done=True)
        elif action in ('expire', 'cancel'):
            turns[slot] = Rating(done=row.done)
        elif action == 'rate':
            turns[slot] = Rating(vote=1, linked=True, done=row.done)
        elif action == 'link':
            turns[slot] = replace(row, linked=True, old=False)
        elif action in ('reverse', 'replay'):
            turns[slot] = replace(row, vote=3 - row.vote if action == 'reverse' else row.vote, old=False)
        return Ratings(tuple(turns), action)


class FeedbackHistory(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.state = Ratings()
        self.loop = asyncio.Runner()
        self.desk = _desk()
        try:
            self.service, self.sources = self.loop.run(self.desk.__aenter__())
            self.loop.run(self._seed())
        except BaseException:
            self.teardown()
            raise

    async def _seed(self):
        self.receipts = {0: await _callback(self.service, 0, 1)}
        await self.service.record_feedback(OTHER, 'vote-0', 2, bot_id='desk')
        feedback = models.MonitoringFeedback
        past = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(days=3)
        await self.service.ap.persistence_mgr.execute_async(
            sa.update(feedback).where(feedback.id == self.receipts[0]).values(timestamp=past)
        )

    def teardown(self):
        try:
            if hasattr(self, 'service'):
                self.loop.run(self.desk.__aexit__(None, None, None))
        finally:
            self.loop.close()

    @rule(data=st.data())
    def act(self, data):
        self.follow(data.draw(st.sampled_from(list(self.state.enabled(len(USERS))))))

    def follow(self, step):
        assert step in self.state.enabled(len(USERS))
        self.loop.run(self._apply(step))
        self.record(f'{self.state.previous} -> {step.action}')
        self.state = self.state.advance(step)

    async def _apply(self, step):
        action, slot = step
        row = self.state.turns[slot]
        if action == 'finish':
            outcome = ('success', 'error')[slot]
            await self.service.update_message_status(CHAT, self.sources[slot], outcome)
            details = await self.service.get_message_details(CHAT, self.sources[slot])
            assert details['message']['status'] == outcome
        elif action == 'expire':
            deleted = await self.service.cleanup_expired_records(CHAT, 1, batch_size=1, max_batches_per_table=1)
            assert deleted['monitoring_feedback'] == 1
            del self.receipts[slot]
        elif action == 'cancel':
            assert await _callback(self.service, slot, 3, sparse=True) is None
            del self.receipts[slot]
        elif action == 'rollback':
            with pytest.raises(RuntimeError, match='interrupted before commit'):
                async with self.service.ap.persistence_mgr.tenant_write_uow(CHAT.workspace_uuid):
                    await _callback(self.service, slot, 3, sparse=True)
                    raise RuntimeError('interrupted before commit')
        else:
            if action in ('rate', 'link'):
                receipt = await _callback(self.service, slot, row.vote or 1, source=self.sources[slot])
            else:
                vote = 3 - row.vote if action == 'reverse' else row.vote
                receipt = await _callback(self.service, slot, vote, sparse=True)
            assert receipt and self.receipts.setdefault(slot, receipt) == receipt

    @invariant()
    def reconciled(self):
        self.loop.run(self._check())

    async def _check(self):
        active = {f'vote-{i}': (i, row) for i, row in enumerate(self.state.turns) if row.vote}
        exported = await self.service.export_feedback(CHAT)
        assert len(exported) == len(active)
        for entry in exported:
            i, row = active[entry['feedback_id']]
            assert entry['id'] == self.receipts[i]
            assert entry['feedback_type'] == ('like' if row.vote == 1 else 'dislike')
            assert entry['feedback_content'] == f'choice-{row.vote}'
            assert (entry['user_id'], entry['message_id']) == (USERS[i], '2')
            assert entry['stream_id'] == (self.sources[i] if row.linked else f'live-{i}')
        waiting = {key for key, (_, row) in active.items() if row.linked and not row.done}
        page, total = await self.service.get_feedback_list(CHAT, execution_statuses=['running'])
        assert total == len(waiting) and {row['feedback_id'] for row in page} == waiting
        stats = await self.service.get_feedback_stats(CHAT, mode='real')
        linked = [row.vote for _, row in active.values() if row.linked]
        assert (stats['total_feedback'], stats['total_likes'], stats['total_dislikes']) == (
            len(linked),
            linked.count(1),
            linked.count(2),
        )
        [foreign] = await self.service.export_feedback(OTHER)
        assert (foreign['feedback_id'], foreign['feedback_type']) == ('vote-0', 'dislike')


def replay(path):
    observed = []
    history = FeedbackHistory(observed.append)
    try:
        history.reconciled()
        for step in path:
            history.follow(step)
            history.reconciled()
    finally:
        history.teardown()
    return observed


@pytest.mark.contract('semantic_feedback_history')
@guided(
    'feedback',
    initial=Ratings(),
    size=len(USERS),
    replay=replay,
    regression=(
        Step('expire', 0),
        Step('rate', 1),
        Step('rollback', 1),
        Step('finish', 1),
        Step('reverse', 1),
        Step('replay', 1),
        Step('cancel', 1),
        Step('rate', 0),
    ),
)
class TestFeedbackHistory(FeedbackHistory.TestCase):
    settings = settings(semantic_examples, stateful_step_count=8)
