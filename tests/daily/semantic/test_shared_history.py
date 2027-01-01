"""A task, a queued Workflow and an account may independently keep the same file alive."""

import asyncio
from contextlib import AsyncExitStack, ExitStack
from dataclasses import dataclass
import datetime as dt
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest
import sqlalchemy as sa

from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.artifact import Artifact
from langbot.pkg.entity.persistence.content import ContentObject
from langbot.pkg.storage import artifacts
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.test_artifact_handoffs import EXECUTION, OWNER, SYSTEM, _core, _pins, _selection, _step

pytestmark = pytest.mark.daily_semantic
BODIES = (b'first', b'second')


async def _schedule(schedules, ids):
    task = await schedules.create_schedule(
        OWNER,
        dict(
            name='Summary',
            schedule_type='interval',
            interval_seconds=86400,
            timezone='UTC',
            action_spec=_selection(ids),
        ),
    )
    return task['uuid']


async def _collect(files, *, limit=100):
    """Probe the file lifetime independently of the queue worker's clock."""
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    with patch.object(artifacts, '_now', return_value=now + dt.timedelta(hours=23)):
        assert await files.collect_expired(SYSTEM, limit=limit) == 0
    with patch.object(artifacts, '_now', return_value=now + dt.timedelta(hours=25)):
        return await files.collect_expired(SYSTEM, limit=limit)


@dataclass(frozen=True)
class Shares:
    available: frozenset[int] = frozenset({0, 1})
    task: int = 0
    queued: int | None = None
    saved: frozenset[int] = frozenset()
    previous: str = 'start'

    @property
    def held(self):
        return self.saved | {self.task} | ({self.queued} if self.queued is not None else set())

    def enabled(self, size):
        for slot in range(size):
            if slot not in self.available:
                yield Step('stale edit', slot)
                continue
            if slot != self.task:
                yield Step('rebind', slot)
            if self.queued is None:
                yield Step('queue', slot)
            yield Step('release' if slot in self.saved else 'retain', slot)
        if self.queued is not None:
            yield Step('cancel')
            yield Step('deliver')
        if self.previous != 'collect':
            yield Step('collect')
        if self.previous not in ('start', 'restart'):
            yield Step('restart')

    def advance(self, step):
        action, slot = step
        task = slot if action == 'rebind' else self.task
        queued = self.queued
        if action == 'queue':
            queued = slot
        elif action in ('cancel', 'deliver'):
            queued = None
        saved = self.saved ^ {slot} if action in ('retain', 'release') else self.saved
        return Shares(self.held if action == 'collect' else self.available, task, queued, saved, action)


class SharedFiles(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.state = Shares()
        self.ledger = {}
        self.resources = ExitStack()
        try:
            self.root = self.resources.enter_context(TemporaryDirectory())
            self.loop = self.resources.enter_context(asyncio.Runner())
            self.core = AsyncExitStack()
            self.resources.callback(self._close)
            self.loop.run(self._open(initialize=True))
        except BaseException:
            self.resources.close()
            raise

    def _close(self):
        self.loop.run(self.core.aclose())

    async def _open(self, initialize=False):
        self.host, self.tasks, self.queue = await self.core.enter_async_context(_core(self.root, initialize=initialize))
        self.files = self.host.artifact_service
        if initialize:
            self.ids = [(await self.files.create(OWNER, 'report.txt', body))['id'] for body in BODIES]
            self.task_id = await _schedule(self.tasks, self.ids[:1])

    def teardown(self):
        self.resources.close()

    @rule(data=st.data())
    def transition(self, data):
        self.apply(data.draw(st.sampled_from(tuple(self.state.enabled(len(BODIES))))))

    def apply(self, step):
        assert step in self.state.enabled(len(BODIES))
        self.loop.run(self._apply(step))
        self.record(f'{self.state.previous} -> {step.action}')
        self.state = self.state.advance(step)

    async def _apply(self, step):
        action, slot = step
        if action == 'restart':
            await self.core.aclose()
            await self._open()
        elif action == 'collect':
            assert await _collect(self.files) == len(self.state.available - self.state.held)
        elif action == 'queue':
            self.pending = await _step(self.host, [self.ids[slot]], f'row:{len(self.ledger)}')
            assert self.pending['run_id'] not in self.ledger
            self.ledger[self.pending['run_id']] = 'queued'
        elif action == 'cancel':
            result = await self.queue.cancel(OWNER, self.pending['request_id'])
            assert result['status'] == 'cancelled'
            self.ledger[self.pending['run_id']] = 'cancelled'
        elif action == 'deliver':
            assert await self.queue.process_next(EXECUTION)
            run = self.pending['run_id']
            original = self.state.queued
            assert self.host.plugin_connector.reads.pop() == (run, [(self.ids[original], BODIES[original])])
            self.ledger[run] = 'completed'
        elif action == 'retain':
            await self.files.retain(OWNER, self.ids[slot])
        elif action == 'release':
            await self.files.release(OWNER, self.ids[slot])
        else:
            update = {'action_spec': _selection([self.ids[slot]])}
            if action == 'stale edit':
                with pytest.raises(FileNotFoundError):
                    await self.tasks.update_schedule(OWNER, self.task_id, update)
            else:
                await self.tasks.update_schedule(OWNER, self.task_id, update)

    @invariant()
    def all_holders_and_bytes_agree(self):
        self.loop.run(self._check())

    async def _check(self):
        task = await self.tasks.get_schedule(OWNER, self.task_id)
        assert task['action_spec']['artifact_ids'] == [self.ids[self.state.task]]
        expected = {(self.ids[self.state.task], 'task_input', self.task_id)}
        if self.state.queued is not None:
            expected.add((self.ids[self.state.queued], 'queued_input', self.pending['run_id']))
        expected.update((self.ids[i], 'principal', f'account:{OWNER.account_uuid}') for i in self.state.saved)
        engine = self.queue.store.engine
        assert await _pins(engine) == expected
        async with engine.connect() as conn:
            assert dict((await conn.execute(sa.select(AgentRun.run_id, AgentRun.status))).all()) == self.ledger
            expiry = dict((await conn.execute(sa.select(Artifact.id, Artifact.expires_at))).all())
            assert set(expiry) == {self.ids[i] for i in self.state.available}
            assert {key for key, value in expiry.items() if value is None} == {self.ids[i] for i in self.state.held}
            stored = await conn.execute(sa.select(ContentObject.owner, ContentObject.value))
            assert sorted(stored) == sorted((self.ids[i], BODIES[i]) for i in self.state.available)


def replay(path):
    observed = []
    machine = SharedFiles(observed.append)
    try:
        machine.all_holders_and_bytes_agree()
        for step in path:
            machine.apply(step)
            machine.all_holders_and_bytes_agree()
    finally:
        machine.teardown()
    return observed


@pytest.mark.contract('semantic_shared_history')
@guided(
    'shared',
    initial=Shares(),
    size=len(BODIES),
    replay=replay,
    regression=(
        Step('queue', 0),
        Step('retain', 0),
        Step('rebind', 1),
        Step('release', 0),
        Step('restart'),
        Step('deliver'),
        Step('collect'),
        Step('stale edit', 0),
    ),
)
class TestSharedHistory(SharedFiles.TestCase):
    settings = settings(semantic_examples, stateful_step_count=8)
