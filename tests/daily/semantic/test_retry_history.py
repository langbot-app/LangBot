"""Command history, queue admission and the Runner must agree across restarts."""

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from langbot.pkg.entity.persistence.runner_state import RunnerState
from langbot.pkg.entity.persistence.transcript import Transcript
from langbot.pkg.pipeline.pool import QueryPoolCapacityError
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.retry_session import Chat
from tests.daily.semantic.storage import storage
from tests.unit_tests.agent.test_orchestrator_integration import TEST_CONTEXT, make_query

pytestmark = pytest.mark.daily_semantic
USERS = ('alice', 'alice_2')


@dataclass(frozen=True)
class State:
    turns: tuple[int, int] = (0, 0)
    previous: str = 'start'

    def enabled(self, size):
        for slot, count in enumerate(self.turns):
            yield Step('answer', slot)
            if count:
                for action in ('retry', 'queue full', 'undo', 'reset'):
                    yield Step(action, slot)
            else:
                yield Step('empty retry', slot)
        if self.previous not in ('start', 'restart'):
            yield Step('restart')

    def advance(self, step):
        counts = list(self.turns)
        if step.action == 'answer':
            counts[step.slot] += 1
        elif step.action == 'undo':
            counts[step.slot] -= 1
        elif step.action == 'reset':
            counts[step.slot] = 0
        return State(tuple(counts), step.action)


class RetryHistory(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.state = State()
        self.expected = {user: [] for user in USERS}
        self.serial = 0
        self.resources = ExitStack()
        try:
            self.path = Path(self.resources.enter_context(TemporaryDirectory())) / 'chat.db'
            self.loop = self.resources.enter_context(asyncio.Runner())
            self._open()
        except BaseException:
            self.resources.close()
            raise

    def _open(self):
        self.db = storage(Transcript, RunnerState, path=self.path)
        self.chat = Chat(self.loop.run(self.db.__aenter__()))

    def teardown(self):
        with self.resources:
            self.loop.run(self.db.__aexit__(None, None, None))

    @rule(data=st.data())
    def interact(self, data):
        step = data.draw(st.sampled_from(list(self.state.enabled(len(USERS)))))
        question = data.draw(st.sampled_from(('again', '你好', '1_2'))) if step.action == 'answer' else None
        self.follow(step, question)

    def follow(self, step, question):
        assert step in self.state.enabled(len(USERS))
        if step.action == 'restart':
            self.loop.run(self.db.__aexit__(None, None, None))
            self._open()
        else:
            self.loop.run(self._apply(USERS[step.slot], step.action, question))
        self.record(f'{self.state.previous} -> {step.action}')
        self.state = self.state.advance(step)

    async def saturated_retry(self, user):
        other = make_query()
        running = await self.chat.pool.add_query(
            bot_uuid=self.chat.bot_id,
            launcher_type=other.launcher_type,
            launcher_id=other.launcher_id,
            sender_id=other.sender_id,
            message_event=other.message_event,
            message_chain=other.message_chain,
            adapter=None,
            execution_context=TEST_CONTEXT,
            enqueue=False,
        )
        with pytest.raises(QueryPoolCapacityError):
            await self.chat.command(user, 'retry')
        assert await self.chat.pool.remove_query(running)

    async def _apply(self, user, action, question):
        turns = self.expected[user]
        if action in ('answer', 'retry'):
            if action == 'retry':
                question, _ = turns.pop()
                assert await self.chat.command(user, 'retry') == 'Regenerating reply'
                assert (await self.chat.take_request(user)).text == question
                # Runner input must see the prefix without the superseded reply.
                assert await self.chat.messages(user) == _messages(turns)
            self.serial += 1
            reply = f'reply {self.serial}'
            await self.chat.answer(user, question, reply)
            turns.append((question, reply))
        elif action == 'queue full':
            await self.saturated_retry(user)
        elif action == 'undo':
            assert await self.chat.command(user, 'undo') == 'Last turn removed'
            turns.pop()
        elif action == 'reset':
            assert await self.chat.command(user, 'new') == 'New conversation started'
            turns.clear()
        else:
            assert action == 'empty retry'
            assert await self.chat.command(user, 'retry') == 'This processor does not support this command'

    @invariant()
    def consistent(self):
        assert not self.chat.pool.queries and not self.chat.pool.cached_queries
        for slot, user in enumerate(USERS):
            assert len(self.expected[user]) == self.state.turns[slot]
            assert self.loop.run(self.chat.messages(user)) == _messages(self.expected[user])


def _messages(turns):
    return [pair for question, reply in turns for pair in [('user', question), ('assistant', reply)]]


def replay(path):
    seen = []
    state = RetryHistory(seen.append)
    try:
        state.consistent()
        for i, step in enumerate(path):
            state.follow(step, f'question {i}')
            state.consistent()
    finally:
        state.teardown()
    return seen


@pytest.mark.contract('semantic_retry_history')
@guided(
    'retry',
    initial=State(),
    replay=replay,
    regression=(Step('answer', 0), Step('queue full', 0), Step('retry', 0)),
    size=len(USERS),
)
class TestRetryHistory(RetryHistory.TestCase):
    settings = settings(semantic_examples, stateful_step_count=8)
