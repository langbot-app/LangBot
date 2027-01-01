"""Reconcile Agent Team cards with durable delegation requests and actual Runner invocations."""

import asyncio
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from tempfile import TemporaryDirectory

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest
import sqlalchemy as sa

from langbot.pkg.entity.persistence.agent_run import AgentRun
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.test_delegated_runs import WORKER, _answer, _installation, _submit, fixtures

pytestmark = pytest.mark.daily_semantic
AGENTS = ('report', 'review')
LOSS = {'submit': None, 'lose request': 'before', 'lose reply': 'after', 'retry': None}


class Echo(fixtures.FakePluginConnector):
    async def run_runner(self, *, context, **kwargs):
        self.contexts.append(context)
        yield _answer(context['event']['data']['instruction'])


@dataclass(frozen=True)
class Attempt:
    # The board can still show a pending dispatch after the Host has finished.
    ledger: str
    shown: str


@dataclass(frozen=True)
class Dispatch:
    cards: tuple[tuple[Attempt, ...], ...] = ((), ())
    previous: str = 'start'

    def enabled(self, size):
        for slot in range(size):
            attempts = self.cards[slot]
            if not attempts:
                for name in ('submit', 'lose request', 'lose reply'):
                    yield Step(name, slot)
                continue
            last = attempts[-1]
            if last.ledger == 'queued':
                yield Step('cancel', slot)
            if last.shown == 'unlinked':
                yield Step('redeliver', slot)
            if last.shown == 'cancelled' and len(attempts) == 1:
                yield Step('retry', slot)
        if any(row and row[-1].ledger == 'queued' for row in self.cards):
            yield Step('drain')
        if self.previous != 'start':
            yield Step('poll')
            if self.previous != 'restart':
                yield Step('restart')

    def advance(self, step):
        action, slot = step
        cards = list(self.cards)
        if action in LOSS:
            status = 'missing' if action == 'lose request' else 'queued'
            cards[slot] += (Attempt(status, 'unlinked' if LOSS[action] else 'queued'),)
        elif action == 'cancel':
            cards[slot] = (*cards[slot][:-1], replace(cards[slot][-1], ledger='cancelled'))
        elif action == 'redeliver' and cards[slot][-1].ledger == 'missing':
            cards[slot] = (*cards[slot][:-1], Attempt('queued', 'unlinked'))
        elif action in ('poll', 'drain'):
            for i, row in enumerate(cards):
                if not row:
                    continue
                last = row[-1]
                if action == 'poll':
                    status = 'queued' if last.ledger == 'missing' else last.ledger
                    cards[i] = (*row[:-1], Attempt(status, status))
                elif last.ledger == 'queued':
                    cards[i] = (*row[:-1], replace(last, ledger='completed'))
        return Dispatch(tuple(cards), action)


class DelegationHistory(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.state = Dispatch()
        self.storage = {}
        self.runner = Echo()
        self.requests = {agent: [] for agent in AGENTS}
        self.runs = {}
        self.resources = ExitStack()
        try:
            self.root = self.resources.enter_context(TemporaryDirectory())
            self.loop = self.resources.enter_context(asyncio.Runner())
            self._open(initialize=True)
        except BaseException:
            self.resources.close()
            raise

    def _open(self, initialize=False):
        self.installation = _installation(self.root, self.storage, self.runner, initialize=initialize)
        self.team, self.queue = self.loop.run(self.installation.__aenter__())

    def teardown(self):
        with self.resources:
            self.loop.run(self.installation.__aexit__(None, None, None))

    @rule(data=st.data())
    def operate(self, data):
        step = data.draw(st.sampled_from(list(self.state.enabled(len(AGENTS)))))
        note = data.draw(st.sampled_from(('again', '交接', '📦'))) if step.action in LOSS else ''
        self.follow(step, note)

    def follow(self, step, note):
        assert step in self.state.enabled(len(AGENTS))
        if step.action == 'restart':
            self.loop.run(self.installation.__aexit__(None, None, None))
            self._open()
        else:
            self.loop.run(self._apply(step, note))
        self.record(f'{self.state.previous} -> {step.action}')
        self.state = self.state.advance(step)

    async def _apply(self, step, note):
        action, slot = step
        if action == 'drain':
            for row in self.state.cards:
                if row and row[-1].ledger == 'queued':
                    assert await self.queue.process_next(WORKER)
            assert not await self.queue.process_next(WORKER)
            return
        board = await self.team.load()
        if action == 'poll':
            assert not (await self.team.sync(board))['unavailable']
            return
        agent = AGENTS[slot]
        card = next((c for c in board['cards'] if c['id'] == agent), None)
        if action in LOSS:
            prompt = f'{agent} {len(self.requests[agent])} {note}'
            self.team.loss = LOSS[action]
            with pytest.raises(TimeoutError) if self.team.loss else nullcontext():
                if action == 'retry':
                    await self.team.submit(board, card, {'id': agent, 'name': agent}, prompt)
                else:
                    await _submit(self.team, board, agent, prompt)
            if not self.team.loss:
                await self.team.save(board)
            self.team.loss = None
            saved = next(c for c in board['cards'] if c['id'] == agent)
            self.requests[agent].append((saved['attempts'][-1]['ref'], prompt))
        elif action == 'cancel':
            ref, _ = self.requests[agent][-1]
            result = await self.team.call('agent.delegation.cancel', request_id=ref)
            assert result['result']['status'] == 'cancelled'
        else:
            assert action == 'redeliver'
            # Deliver an outstanding request again, losing the reply before the next save.
            attempt = card['attempts'][-1]
            await self.team.admit(card, attempt)
            assert self.runs.setdefault(attempt['ref'], attempt['agent_run']) == attempt['agent_run']

    @invariant()
    def consistent(self):
        self.loop.run(self._check())

    async def _check(self):
        board = await self.team.load()
        cards = {card['id']: card for card in board['cards']}
        assert len(cards) == len(board['cards']) == sum(map(bool, self.state.cards))
        ledger, calls, refs = {}, [], set()
        for agent, expected in zip(AGENTS, self.state.cards, strict=True):
            if not expected:
                continue
            card = cards[agent]
            assert card['call_count'] == len(expected)
            assert card['state'] == {'completed': 'done', 'cancelled': 'failed'}.get(expected[-1].shown, 'running')
            for model, attempt, (ref, prompt) in zip(expected, card['attempts'], self.requests[agent], strict=True):
                assert ref and ref not in refs and attempt['ref'] == ref
                refs.add(ref)
                unlinked = model.shown == 'unlinked'
                assert attempt['status'] == ('queued' if unlinked else model.shown)
                assert attempt.get('output', '') == (prompt if model.shown == 'completed' else '')
                if unlinked:
                    assert attempt['_dispatch']['prompt_template'] == prompt and 'agent_run' not in attempt
                else:
                    assert '_dispatch' not in attempt
                response = await self.team.call('agent.delegation.receipt', request_id=ref)
                if model.ledger == 'missing':
                    assert not response['ok']
                    continue
                run = response['result']
                key = self.runs.setdefault(ref, run['run_id'])
                assert key == run['run_id'] and key not in ledger
                if not unlinked:
                    assert attempt['agent_run'] == key
                assert run['status'] == model.ledger
                assert run['result_summary'] == (prompt if model.ledger == 'completed' else '')
                ledger[key] = (agent, model.ledger)
                if model.ledger == 'completed':
                    calls.append((key, prompt))
        actual = [(ctx['run_id'], ctx['event']['data']['instruction']) for ctx in self.runner.contexts]
        assert sorted(actual) == sorted(calls)
        async with self.queue.store.engine.connect() as conn:
            rows = await conn.execute(sa.select(AgentRun.run_id, AgentRun.agent_id, AgentRun.status))
            assert {key: (agent, status) for key, agent, status in rows} == ledger


def replay(path):
    seen = []
    history = DelegationHistory(seen.append)
    try:
        history.consistent()
        for step in path:
            history.follow(step, 'handoff')
            history.consistent()
    finally:
        history.teardown()
    return seen


@pytest.mark.contract('semantic_delegation_history')
@guided(
    'delegation',
    initial=Dispatch(),
    size=len(AGENTS),
    replay=replay,
    regression=(
        Step('lose reply', 0),
        Step('submit', 1),
        Step('cancel', 0),
        Step('restart'),
        Step('redeliver', 0),
        Step('poll'),
        Step('drain'),
        Step('poll'),
    ),
)
class TestDelegationHistory(DelegationHistory.TestCase):
    settings = settings(semantic_examples, stateful_step_count=8)
