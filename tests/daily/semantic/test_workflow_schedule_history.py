"""Workflow version history, operator pauses and scheduler dispatch share a durable identity."""

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass, replace
import datetime as dt
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule
import pytest

from langbot.pkg.api.application.contracts import ApplicationAPIException
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.test_scheduled_workflows import WORKSPACE, _graph, _services

pytestmark = pytest.mark.daily_semantic
STARTS = ('orders', 'refunds')
ZONES = ('UTC', 'Asia/Kathmandu', 'Pacific/Marquesas')


@dataclass(frozen=True)
class Definition:
    starts: tuple[str, ...] = STARTS
    hour: int = 8
    zone: str = 'UTC'
    name: str = 'Daily'

    def graph(self):
        if not self.starts:
            return _graph({'type': 'message'})
        nodes = []
        for key in self.starts:
            config = {
                'type': 'schedule',
                'bot_uuid': 'reports',
                'targets': [{'type': 'group', 'id': key}],
                'cron': f'15 {self.hour} * * *',
            }
            nodes.append({'type': 'start', 'id': key, 'name': key.title(), 'config': config})
        return {'nodes': nodes, 'edges': []}


@dataclass(frozen=True)
class ScheduleState:
    """Two starts witness every toggle pair. Version one always restores both."""

    visible: bool = True
    paused: frozenset[int] = frozenset()
    saved: bool = False
    previous: str = 'start'

    def enabled(self, size):
        if self.previous == 'start':
            yield Step('create')
            return
        yield Step('edit')
        if self.previous != 'restart':
            yield Step('restart')
        if self.saved:
            yield Step('restore')
            yield Step('stale restore')
        if self.visible:
            yield Step('remove')
            for slot in range(len(STARTS)):
                verb = 'resume' if slot in self.paused else 'pause'
                yield Step(verb, slot)
                yield Step(verb + ' during save', slot)

    def advance(self, step):
        action, slot = step
        visible = self.visible
        if action in ('edit', 'remove', 'restore'):
            visible = action != 'remove'
        saved = self.saved or action in ('edit', 'remove') or action.endswith(' during save')
        paused = self.paused if slot is None else self.paused ^ {slot}
        return ScheduleState(visible, paused, saved, action)


class WorkflowSchedules(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.versions = [Definition()]
        self.paused = set()
        self.task_ids = {}
        self.previous = 'start'
        self.stale_revision = None
        self.resources = ExitStack()
        try:
            self.path = Path(self.resources.enter_context(TemporaryDirectory())) / 'flows.db'
            self.loop = self.resources.enter_context(asyncio.Runner())
            self._open()
        except BaseException:
            self.resources.close()
            raise

    def _open(self):
        self.services = _services(path=self.path)
        self.flows, self.tasks = self.loop.run(self.services.__aenter__())

    def teardown(self):
        with self.resources:
            self.loop.run(self.services.__aexit__(None, None, None))

    def _record(self, action):
        self.record(f'{self.previous} -> {action}')
        self.previous = action

    @initialize()
    def create(self):
        initial = self.versions[0]
        self.key = self.loop.run(
            self.flows.create_workflow(
                WORKSPACE, {'name': initial.name, 'graph': initial.graph(), 'timezone': initial.zone}
            )
        )
        self._record('create')

    def _saved(self, definition):
        self.stale_revision = self.revision
        if definition != self.versions[-1]:
            self.versions.append(definition)

    @rule(
        starts=st.lists(st.sampled_from(STARTS), unique=True, max_size=2),
        hour=st.integers(0, 23),
        zone=st.sampled_from(ZONES),
    )
    def edit(self, starts, hour, zone):
        removed = self.versions[-1].starts and not starts
        new = replace(self.versions[-1], starts=tuple(starts), hour=hour if starts else 0, zone=zone)
        fields = {'config_revision': self.revision, 'graph': new.graph(), 'timezone': zone}
        self.loop.run(self.flows.update_workflow(WORKSPACE, self.key, fields))
        self._saved(new)
        self._record('remove' if removed else 'edit')

    @precondition(lambda self: len(self.versions) > 1)
    @rule(data=st.data())
    def restore(self, data):
        self._restore(data.draw(st.integers(1, len(self.versions) - 1)))

    def _restore(self, version):
        assert 1 <= version < len(self.versions)
        self.loop.run(self.flows.restore_version(WORKSPACE, self.key, version, expected_revision=self.revision))
        self._saved(self.versions[version - 1])
        self._record('restore')

    @precondition(lambda self: self.stale_revision is not None)
    @rule()
    def stale_restore(self):
        with pytest.raises(ApplicationAPIException) as caught:
            self.loop.run(self.flows.restore_version(WORKSPACE, self.key, 1, expected_revision=self.stale_revision))
        assert caught.value.error.status_code == 409
        self._record('stale restore')

    @precondition(lambda self: bool(self.versions[-1].starts))
    @rule(data=st.data(), overlap=st.booleans())
    def toggle(self, data, overlap):
        self._toggle(data.draw(st.sampled_from(self.versions[-1].starts)), overlap)

    def _toggle(self, key, overlap):
        assert key in self.versions[-1].starts
        pause = key not in self.paused
        change = self.tasks.pause_schedule if pause else self.tasks.resume_schedule
        if overlap:
            # The operator saves after the workflow editor reads its projection snapshot.
            read = self.tasks.repository.list_tasks

            async def toggle_after_read(*args, **kwargs):
                snapshot = await read(*args, **kwargs)
                await change(WORKSPACE, self.task_ids[key])
                return snapshot

            new = replace(self.versions[-1], name=self.versions[-1].name + '!')
            with patch.object(self.tasks.repository, 'list_tasks', toggle_after_read):
                self.loop.run(self.flows.update_workflow(WORKSPACE, self.key, {'name': new.name}))
            self._saved(new)
        else:
            self.loop.run(change(WORKSPACE, self.task_ids[key]))
        self.paused.symmetric_difference_update({key})
        self._record(('pause' if pause else 'resume') + (' during save' if overlap else ''))

    @precondition(lambda self: self.previous != 'restart')
    @rule()
    def restart(self):
        self.loop.run(self.services.__aexit__(None, None, None))
        self._open()
        assert self.loop.run(self.flows.reconcile_all_schedules()) == 1
        self._record('restart')

    @invariant()
    def history_and_dispatch_match(self):
        self.loop.run(self._check())

    async def _check(self):
        expected = self.versions[-1]
        workflow = await self.flows.get_workflow(WORKSPACE, self.key)
        if self.previous in ('pause', 'resume', 'stale restore', 'restart'):
            assert self.revision == workflow['config_revision']
        self.revision = workflow['config_revision']
        assert (workflow['name'], workflow['timezone'], workflow['graph']) == (
            expected.name,
            expected.zone,
            expected.graph(),
        )
        versions = await self.flows.list_versions(WORKSPACE, self.key)
        assert [(r['version'], r['name'], r['timezone']) for r in reversed(versions)] == [
            (i, v.name, v.zone) for i, v in enumerate(self.versions, 1)
        ]
        visible = await self.tasks.list_schedules(WORKSPACE)
        assert sorted(row['owner_key'] for row in visible) == sorted(expected.starts)
        dispatch = {}
        for row in visible:
            key = row['owner_key']
            assert row['uuid'] == self.task_ids.setdefault(key, row['uuid'])
            assert row['owner_ref'] == self.key
            assert row['archive_reason'] is None and row['archived_at'] is None
            action = row['action_spec']
            assert (action['workflow_uuid'], action['start_step_id']) == (self.key, key)
            assert action['targets'] == [{'type': 'group', 'id': key}]
            assert row['timezone'] == expected.zone
            assert row['cron_expression'] == f'15 {expected.hour} * * *'
            assert row['manual_paused'] is (key in self.paused)
            if key in self.paused:
                assert row['status'] == 'paused' and row['next_run_at'] is None
                continue
            assert row['status'] == 'active'
            due = dt.datetime.fromisoformat(row['next_run_at'])
            wall = due.replace(tzinfo=dt.timezone.utc).astimezone(ZoneInfo(expected.zone))
            assert (wall.hour, wall.minute) == (expected.hour, 15)
            dispatch[row['uuid']] = (row['schedule_version'], due)
        ready = await self.tasks.repository.horizon_scan(dt.datetime.max)
        assert {r['task_uuid']: (r['schedule_version'], r['next_run_at']) for r in ready} == dispatch

    def follow(self, step, index):
        action, slot = step
        if action == 'create':
            self.create()
        elif action in ('edit', 'remove'):
            self.edit(STARTS if action == 'edit' else (), index, ZONES[index % len(ZONES)])
        elif action == 'restore':
            self._restore(1)
        elif action == 'stale restore':
            self.stale_restore()
        elif action == 'restart':
            self.restart()
        else:
            self._toggle(STARTS[slot], action.endswith(' during save'))


def replay(path):
    observed = []
    machine = WorkflowSchedules(observed.append)
    try:
        for index, step in enumerate(path):
            machine.follow(step, index)
            machine.history_and_dispatch_match()
    finally:
        machine.teardown()
    return observed


@pytest.mark.contract('semantic_schedule_history')
@guided(
    'schedule',
    initial=ScheduleState(),
    replay=replay,
    regression=(
        Step('create'),
        Step('pause during save', 0),
        Step('remove'),
        Step('restart'),
        Step('restore'),
        Step('resume during save', 0),
    ),
)
class TestWorkflowScheduleHistory(WorkflowSchedules.TestCase):
    settings = settings(semantic_examples, stateful_step_count=8)
