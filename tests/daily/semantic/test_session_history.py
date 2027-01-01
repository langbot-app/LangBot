"""Check platform events, late links and session retention against an independent inbox."""

import asyncio
from collections import Counter
from dataclasses import dataclass, replace
import datetime as dt
from unittest.mock import patch

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from langbot.pkg.agent.runner import event_log_store
from langbot.pkg.entity.persistence import monitoring as models
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.workflow import WorkflowExecution, WorkflowExecutionStep, WorkflowMemory
from langbot.pkg.persistence.session_summary_writer import SessionSummaryWriter
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.test_session_summaries import CHAT, ROUTE, _ingress, _monitor

pytestmark = pytest.mark.daily_semantic
GROUPS = ('A_b', 'a_b')


@dataclass(frozen=True)
class Delivery:
    identified: bool = False
    message: str = 'none'
    replied: bool = False


@dataclass(frozen=True)
class Inbox:
    entries: tuple[Delivery, ...] = (Delivery(), Delivery())
    cleaned: int = 0
    previous: str = 'start'

    def enabled(self, size):
        if self.cleaned < size:
            yield Step('clean')
        for slot, entry in enumerate(self.entries):
            yield Step('replay', slot)
            if not entry.identified:
                yield Step('identify', slot)
            if not entry.replied:
                yield Step('reply', slot)
            if entry.message == 'none':
                yield Step('record', slot)
            elif entry.message == 'pending':
                yield Step('link', slot)
                yield Step('rollback', slot)
            else:
                yield Step('relink', slot)

    def advance(self, step):
        action, slot = step
        entries = list(self.entries)
        if action == 'identify':
            entries[slot] = replace(entries[slot], identified=True)
        elif action == 'reply':
            entries[slot] = replace(entries[slot], replied=True)
        elif action in ('record', 'link'):
            entries[slot] = replace(entries[slot], message='pending' if action == 'record' else 'linked')
        return Inbox(tuple(entries), self.cleaned + (action == 'clean'), action)


class Sessions(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.state = Inbox()
        self.messages = {}
        self.members = {}
        self.loop = asyncio.Runner()
        self.db = _monitor(
            AgentRun,
            models.MonitoringLLMCall,
            models.MonitoringToolCall,
            models.MonitoringEmbeddingCall,
            models.MonitoringError,
            models.MonitoringFeedback,
            WorkflowExecutionStep,
            WorkflowExecution,
            WorkflowMemory,
        )
        try:
            self.service = self.loop.run(self.db.__aenter__())
            self.loop.run(self._seed())
        except BaseException:
            self.teardown()
            raise

    async def _seed(self):
        # Expire only older receipts. The live transfers always fall within retention.
        today = dt.datetime.now(dt.timezone.utc)
        self.since = (today - dt.timedelta(days=1)).replace(tzinfo=None)
        for slot, group in enumerate(GROUPS):
            base = f'group_{group}'
            with patch.object(event_log_store, '_utc_now', return_value=today - dt.timedelta(days=4 - slot)):
                await _ingress(self.service, f'old-{slot}', base, route='archive')
            await _ingress(self.service, f'in-{slot}', base)

    def teardown(self):
        try:
            if hasattr(self, 'service'):
                self.loop.run(self.db.__aexit__(None, None, None))
        finally:
            self.loop.close()

    @rule(data=st.data())
    def interact(self, data):
        step = data.draw(st.sampled_from(list(self.state.enabled(len(GROUPS)))))
        actor = data.draw(st.sampled_from(['42', '_%', '用户', 'B_3'])) if step.action == 'identify' else None
        self.follow(step, actor)

    def follow(self, step, actor):
        assert step in self.state.enabled(len(GROUPS))
        self.loop.run(self._apply(step, actor))
        self.record(f'{self.state.previous} -> {step.action}')
        self.state = self.state.advance(step)

    async def _apply(self, step, actor):
        action, slot = step
        service = self.service
        if action == 'clean':
            result = await service.cleanup_expired_records(CHAT, 1, batch_size=1, max_batches_per_table=1)
            assert result['monitoring_session_receipts'] == 1 and sum(result.values()) == 1
            return
        base, key = f'group_{GROUPS[slot]}', f'in-{slot}'
        if action == 'identify':
            self.members[slot] = actor
            await _ingress(service, key, base, actor, f'Sender {slot}')
        elif action == 'replay':
            await _ingress(service, key, base)
        elif action in ('record', 'reply'):
            reply = action == 'reply'
            identity = await service.record_message(
                CHAT,
                **ROUTE,
                message_content=f'{action}-{slot}',
                session_id=base + '#desk',
                event_id=key if reply else None,
                role='assistant' if reply else 'user',
            )
            if not reply:
                self.messages[slot] = identity
        elif action == 'rollback':
            link = SessionSummaryWriter.link_event

            async def interrupted(*args, **kwargs):
                await link(*args, **kwargs)
                raise RuntimeError('interrupted before commit')

            with (
                patch.object(SessionSummaryWriter, 'link_event', interrupted),
                pytest.raises(RuntimeError, match='interrupted before commit'),
            ):
                await service.link_execution_message(CHAT, self.messages[slot], f'run-{slot}', key)
        else:
            assert action in ('link', 'relink')
            await service.link_execution_message(CHAT, self.messages[slot], f'run-{slot}', key)

    @invariant()
    def consistent(self):
        self.loop.run(self._check())

    async def _check(self):
        counts = {}
        for slot, entry in enumerate(self.state.entries):
            group = GROUPS[slot]
            base = f'group_{group}'
            topic = base + '#desk'
            member = f'groupmember_{len(group)}_{group}_{self.members.get(slot)}'
            key = f'in-{slot}'
            # Every message counts. Only a linked non-assistant can replace its ingress.
            fresh = []
            if entry.message != 'linked':
                fresh.append((member if entry.identified else base, 'user', key))
            if entry.message != 'none':
                fresh.append((topic, 'user', key if entry.message == 'linked' else None))
            if entry.replied:
                fresh.append((topic, 'assistant', key))

            details, total = await self.service.get_messages(
                CHAT, bot_ids=['desk'], session_ids=[base, member, topic], start_time=self.since
            )
            assert total == len(fresh)
            assert Counter((r['session_id'], r['role'], r['event_id']) for r in details) == Counter(fresh)
            # The sealed older contribution still belongs to the active base conversation.
            expected = Counter([base, *(owner for owner, _, _ in fresh)])
            rows, total = await self.service.get_sessions(CHAT, launcher_id=group)
            assert total == len(expected)
            assert {r['session_id']: r['message_count'] for r in rows} == expected
            [seated] = [r for r in rows if r['session_id'] == base]
            assert seated['pipeline_id'] == ('archive' if expected[base] == 1 else 'inbox')
            counts[base] = sum(expected.values())
        picker = await self.service.get_session_candidates(CHAT, types=['group'])
        assert picker['total'] == len(counts)
        assert {c['session']: c['message_count'] for c in picker['candidates']} == counts


def replay(path):
    observed = []
    machine = Sessions(observed.append)
    try:
        machine.consistent()
        for step in path:
            machine.follow(step, 'sender')
            machine.consistent()
    finally:
        machine.teardown()
    return observed


@pytest.mark.contract('semantic_monitoring_session_history')
@guided(
    'sessions',
    initial=Inbox(),
    replay=replay,
    regression=(
        Step('reply', 0),
        Step('identify', 0),
        Step('record', 0),
        Step('rollback', 0),
        Step('clean'),
        Step('link', 0),
        Step('replay', 0),
    ),
    size=len(GROUPS),
)
class TestSessionHistory(Sessions.TestCase):
    settings = settings(semantic_examples, stateful_step_count=8)
