"""Track a keyed task, its attempts and the files each attempt publishes."""

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass, replace
from tempfile import TemporaryDirectory

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest
import sqlalchemy as sa

from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.artifact import ArtifactReference
from langbot.pkg.entity.persistence.schedule import ScheduledTask, ScheduledWorkspaceCounter
from langbot.pkg.schedule.spi import ScheduledExecutionContext
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.test_task_publication import OWNER, WORKSPACE, _link, _replica, _task

pytestmark = pytest.mark.daily_semantic
OTHER = replace(OWNER, principal=replace(OWNER.principal, account_uuid='other-member'))


@dataclass(frozen=True)
class Attempt:
    status: str = 'running'
    output: str = 'draft'


@dataclass(frozen=True)
class TaskState:
    attempts: tuple[Attempt, ...] = ()
    archived: bool = False
    previous: str = 'start'

    def enabled(self, size):
        if not self.attempts:
            yield Step('submit')
            return
        yield Step('replay')
        if self.previous != 'restart':
            yield Step('restart')
        if not self.archived:
            yield Step('archive')
        last = self.attempts[-1]
        if last.status == 'running':
            yield Step('publish')
            yield Step('fail')
            yield Step('complete')
        elif last.status == 'failed' and not self.archived and len(self.attempts) == 1:
            yield Step('retry')
        for i, attempt in enumerate(self.attempts):
            if attempt.output == 'persistent':
                yield Step('release', i)
            if attempt.output == 'temporary':
                yield Step('retain', i)

    def advance(self, step):
        action, slot = step
        attempts = list(self.attempts)
        if action in ('submit', 'retry'):
            attempts.append(Attempt())
        elif action == 'publish' and attempts[-1].output == 'draft':
            attempts[-1] = replace(attempts[-1], output='persistent')
        elif action in ('fail', 'complete'):
            attempts[-1] = replace(attempts[-1], status='failed' if action == 'fail' else 'completed')
        elif action in ('release', 'retain'):
            attempts[slot] = replace(attempts[slot], output='temporary' if action == 'release' else 'persistent')
        return TaskState(tuple(attempts), self.archived or action == 'archive', action)


class TaskHistory(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.state = TaskState()
        self.launches = []
        self.runs = []
        self.resources = ExitStack()
        try:
            self.root = self.resources.enter_context(TemporaryDirectory())
            self.loop = self.resources.enter_context(asyncio.Runner())
            self._open(initialize=True)
            self.task = self.loop.run(_task(self.service))
        except BaseException:
            self.resources.close()
            raise

    def _open(self, initialize=False):
        self.replica = _replica(self.root, self.launches, initialize=initialize)
        self.service = self.loop.run(self.replica.__aenter__())
        self.files = self.service.ap.artifact_service

    def teardown(self):
        with self.resources:
            self.loop.run(self.replica.__aexit__(None, None, None))

    @rule(data=st.data())
    def operate(self, data):
        step = data.draw(st.sampled_from(list(self.state.enabled(1))))
        payload = data.draw(st.binary(max_size=32)) if step.action in ('submit', 'retry') else None
        self.follow(step, payload)

    def follow(self, step, payload):
        assert step in self.state.enabled(1)
        if step.action == 'restart':
            self.loop.run(self.replica.__aexit__(None, None, None))
            self._open()
        else:
            self.loop.run(self._apply(step, payload))
        self.record(f'{self.state.previous} -> {step.action}')
        self.state = self.state.advance(step)

    async def _apply(self, step, payload):
        action, slot = step
        repo = self.service.repository
        if action in ('submit', 'replay'):
            receipt = await self.service.trigger_schedule(OWNER, self.task, idempotency_key='report')
            assert receipt is not None
            if action == 'replay':
                assert (receipt['uuid'], receipt['status']) == (self.runs[0][0], self.state.attempts[0].status)
                return
            row = await repo.get_run(WORKSPACE, self.task, receipt['uuid'])
            self.first = ScheduledExecutionContext(
                WORKSPACE, self.task, row.uuid, row.occurrence_key, 'manual', row.scheduled_for
            )
            await self._stage(self.first, payload)
        elif action == 'retry':
            key = self.first.occurrence_key + ':retry:2'
            row = await repo.schedule_retry(
                WORKSPACE, self.task, scheduled_for=self.first.scheduled_for, attempt=2, occurrence_key=key
            )
            assert await repo.claim_retry(WORKSPACE, row.uuid)
            await self._stage(
                replace(self.first, run_uuid=row.uuid, occurrence_key=key, trigger_source='retry', attempt=2), payload
            )
        elif action == 'archive':
            await self.service.archive_schedule(OWNER, self.task)
        elif action in ('release', 'retain'):
            method = self.files.release if action == 'release' else self.files.retain
            await method(OWNER, self.runs[slot][2])
        else:
            run_id, run, output, _ = self.runs[-1]
            if action == 'publish':
                await self.files.commit_run_outputs(run, [output], manager_context=OWNER)
            else:
                status = 'completed' if action == 'complete' else 'failed'
                await repo.complete_run(WORKSPACE, run_id, status, agent_run_id=run.trigger_principal.run_id)
                await RunLedgerStore(repo.engine).finalize_run(run_id=run.trigger_principal.run_id, status=status)
                assert await self.files.expire_run_outputs(run) == int(self.state.attempts[-1].output == 'draft')

    async def _stage(self, attempt, payload):
        name = f'reporter-{attempt.attempt}'
        await _link(self.service, attempt, name)
        run = ExecutionContext.from_request(OWNER).for_run(name)
        output = await self.files.create_run_output(run, 'report.bin', payload, 'application/octet-stream')
        self.runs.append((attempt.run_uuid, run, output['id'], payload))

    @invariant()
    def history_and_files_agree(self):
        self.loop.run(self._check())

    async def _check(self):
        rows = await self.service.list_runs(OWNER, self.task)
        assert len(rows) == len(self.state.attempts)
        assert self.launches == ([self.runs[0][0]] if self.runs else [])
        receipts = {r['uuid']: r for r in rows}
        pinned = []
        ledger = {}
        for n, (attempt, row) in enumerate(zip(self.state.attempts, self.runs, strict=True), 1):
            key, run, output, payload = row
            receipt = receipts[key]
            expected_id = f'reporter-{n}'
            ledger[expected_id] = attempt.status
            assert receipt['attempt'] == n and receipt['status'] == attempt.status
            assert receipt['agent_run_id'] == run.trigger_principal.run_id == expected_id
            assert receipt['trigger_source'] == ('manual' if n == 1 else 'retry')
            if attempt.output == 'draft':
                assert 'output_artifact_ids' not in receipt
            else:
                assert receipt['output_artifact_ids'] == [output]
                data = await self.files.read(OWNER, output)
                assert (data['content'], data['metadata']['lifecycle']) == (payload, attempt.output)
                if attempt.output == 'persistent':
                    pinned.append(output)
        hidden = await self.service.list_runs(OTHER, self.task)
        assert {r['uuid'] for r in hidden} == receipts.keys()
        assert all('output_artifact_ids' not in r for r in hidden)
        async with self.service.repository.engine.connect() as conn:
            assert dict((await conn.execute(sa.select(AgentRun.run_id, AgentRun.status))).all()) == ledger
            status = await conn.scalar(sa.select(ScheduledTask.status))
            assert status == ('archived' if self.state.archived else 'active')
            count = await conn.scalar(sa.select(ScheduledWorkspaceCounter.running_count))
            assert count == (sum(a.status == 'running' for a in self.state.attempts) if self.runs else None)
            assert sorted(await conn.scalars(sa.select(ArtifactReference.artifact_id))) == sorted(pinned)


def replay(path):
    observed = []
    history = TaskHistory(observed.append)
    try:
        history.history_and_files_agree()
        for step in path:
            history.follow(step, b'identical report')
            history.history_and_files_agree()
    finally:
        history.teardown()
    return observed


@pytest.mark.contract('semantic_task_history')
@guided(
    'tasks',
    initial=TaskState(),
    replay=replay,
    regression=tuple(
        Step(a) for a in ('submit', 'publish', 'fail', 'retry', 'publish', 'archive', 'restart', 'replay')
    ),
)
class TestTaskHistory(TaskHistory.TestCase):
    settings = settings(semantic_examples, stateful_step_count=8)
