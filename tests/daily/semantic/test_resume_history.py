"""Follow two interactive Workflow runs through their questions, receipts and session memory."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.service import workflow_run
from langbot.pkg.entity.persistence.workflow import WorkflowMemory
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.test_interrupted_workflows import _graph
from tests.daily.semantic.test_scheduled_workflows import WORKSPACE, _services
from tests.unit_tests.workflow.test_loops_tables import node
from tests.unit_tests.workflow.test_service import request_context

pytestmark = pytest.mark.daily_semantic
OPERATOR = request_context(WORKSPACE)


@asynccontextmanager
async def panel():
    graph = _graph(
        node('pick', 'ask', text='Go?', options=[{'id': 'go', 'label': 'Next'}]),
        node(
            'form',
            'ask',
            text='How many?',
            mode='form',
            fields=[{'key': 'amount', 'type': 'number', 'description': 'Units', 'required': True}],
            options=[{'id': 'save', 'label': 'Save'}],
        ),
        node(
            'save', 'remember', scope='session', items=[{'key': 'total', 'op': 'increment', 'value': '{{form.amount}}'}]
        ),
        node('done', 'reply', text='Saved {{form.amount}}'),
    )
    graph['edges'][1]['branch'] = 'go'
    graph['edges'][2]['branch'] = 'save'
    async with _services() as (service, _):
        key = await service.create_workflow(WORKSPACE, {'graph': graph})
        try:
            yield service, key
        finally:
            pending = [run.task for run in workflow_run._waiting.values() if run.workflow_uuid == key]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)


async def start(service, key, slot, total):
    return await workflow_run.run_workflow(
        service.ap,
        OPERATOR,
        key,
        f'input-{slot}',
        interactive=True,
        session_id=f'room-{slot}',
        memory={'session': {'total': total}},
    )


async def answer(service, key, interaction, **values):
    return await workflow_run.run_workflow(
        service.ap, OPERATOR, key, '', answer={'interaction_id': interaction, **values}
    )


@dataclass(frozen=True)
class Panel:
    stages: tuple[str, ...] = ('new', 'new')
    previous: str = 'start'

    def enabled(self, size):
        for slot in range(size):
            stage = self.stages[slot]
            if stage == 'new':
                yield Step('open', slot)
            if stage in ('choice', 'form'):
                yield Step('choose' if stage == 'choice' else 'finish', slot)
                yield Step('double submit', slot)
                yield Step('reject', slot)
                yield Step('cancel', slot)
            if stage not in ('new', 'choice'):
                yield Step('late', slot)

    def advance(self, step):
        action, slot = step
        stages = list(self.stages)
        if action == 'open':
            stages[slot] = 'choice'
        elif action in ('choose', 'finish', 'double submit'):
            stages[slot] = 'form' if stages[slot] == 'choice' else 'completed'
        elif action == 'cancel':
            stages[slot] = 'cancelled'
        return Panel(tuple(stages), action)


class ResumeHistory(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.state = Panel()
        self.runs, self.first, self.amounts = {}, {}, {}
        self.loop = asyncio.Runner()
        self.scope = panel()
        try:
            self.service, self.key = self.loop.run(self.scope.__aenter__())
        except BaseException:
            self.loop.close()
            raise

    def teardown(self):
        try:
            self.loop.run(self.scope.__aexit__(None, None, None))
        finally:
            self.loop.close()

    @rule(data=st.data())
    def interact(self, data):
        step = data.draw(st.sampled_from(tuple(self.state.enabled(2))))
        filling = step.action in ('finish', 'double submit') and self.state.stages[step.slot] == 'form'
        amount = data.draw(st.integers(1, 9)) if filling else 1
        self.follow(step, amount)

    def follow(self, step, amount):
        assert step in self.state.enabled(2)
        self.loop.run(self._apply(step, amount))
        self.record(f'{self.state.previous} -> {step.action}')
        self.state = self.state.advance(step)

    async def _apply(self, step, amount):
        action, slot = step
        if action == 'open':
            result = await start(self.service, self.key, slot, slot)
            assert result['status'] == 'waiting'
            self.runs[slot] = result
            self.first[slot] = result['question']['interaction_id']
            return
        if action == 'late':
            with pytest.raises(ValueError, match='no longer waiting'):
                await answer(self.service, self.key, self.first[slot], cancel=True)
            return
        run = self.runs[slot]
        question = run['question']['interaction_id']
        choice = self.state.stages[slot] == 'choice'
        args = self.service, self.key, question
        if action == 'reject':
            with pytest.raises(ValueError, match='buttons' if choice else 'required'):
                await answer(*args, action_id='absent', values={})
            return
        if action == 'cancel':
            result = await answer(*args, cancel=True)
        else:
            payload = {'action_id': 'go'} if choice else {'values': {'amount': amount}}
            if not choice:
                self.amounts[slot] = amount
            if action == 'double submit':
                result, retry = await asyncio.gather(
                    answer(*args, **payload), answer(*args, **payload), return_exceptions=True
                )
                assert isinstance(retry, ValueError) and 'no longer waiting' in str(retry)
            else:
                result = await answer(*args, **payload)
        assert result['execution_uuid'] == run['execution_uuid']
        self.runs[slot] = result

    @invariant()
    def consistent(self):
        self.loop.run(self._check())

    async def _check(self):
        page = await self.service.get_executions(OPERATOR, self.key)
        rows = {row['uuid']: row for row in page['executions']}
        assert len(rows) == page['total'] == len(self.runs)
        waiting = set()
        for slot, run in self.runs.items():
            stage = self.state.stages[slot]
            row = rows[run['execution_uuid']]
            assert row['session_id'] == run['session_id'] == f'room-{slot}'
            assert row['input_text'] == f'input-{slot}'
            if stage == 'cancelled':
                assert run['status'] == 'cancelled' and row['status'] == 'failed'
                continue
            texts = [f'input-{slot}', 'Go?']
            if stage != 'choice':
                texts += ['Next', 'How many?']
            if stage == 'completed':
                amount = self.amounts[slot]
                assert run['status'] == row['status'] == 'completed'
                assert [s['node_id'] for s in run['steps']] == ['start', 'pick', 'form', 'save', 'done']
                texts += [f'Units: {amount}', f'Saved {amount}']
            else:
                assert run['status'] == 'waiting' and row['status'] == 'running'
                assert run['question']['kind'] == stage
                waiting.add(run['question']['interaction_id'])
            assert [entry['text'] for entry in run['history']] == texts
            assert run['memory'] == {'session': {'total': slot + self.amounts.get(slot, 0)}}
        assert waiting == {k for k, run in workflow_run._waiting.items() if run.workflow_uuid == self.key}
        # Test-panel memory must not create persistent entries for live conversations.
        db = self.service.ap.persistence_mgr
        assert not (await db.execute_async(sa.select(WorkflowMemory.id))).first()


def replay(path):
    observed = []
    history = ResumeHistory(observed.append)
    try:
        history.consistent()
        for step in path:
            history.follow(step, 3)
            history.consistent()
    finally:
        history.teardown()
    return observed


@pytest.mark.contract('semantic_resume_history')
@guided(
    'resume',
    initial=Panel(),
    size=2,
    replay=replay,
    regression=(
        Step('open', 0),
        Step('open', 1),
        Step('double submit', 0),
        Step('cancel', 1),
        Step('late', 1),
        Step('reject', 0),
        Step('finish', 0),
        Step('late', 0),
    ),
)
class TestResumeHistory(ResumeHistory.TestCase):
    settings = settings(semantic_examples, stateful_step_count=8)
