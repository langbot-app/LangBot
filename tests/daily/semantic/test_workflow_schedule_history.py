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
from tests.daily.semantic.test_scheduled_workflows import WORKSPACE, _graph, _services

pytestmark = pytest.mark.daily_semantic


@dataclass(frozen=True)
class Definition:
    starts: tuple[str, ...] = ('orders', 'refunds')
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


class WorkflowSchedules(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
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
        event(f'{self.previous} -> {action}')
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
        starts=st.lists(st.sampled_from(('orders', 'refunds')), unique=True, max_size=2),
        hour=st.integers(0, 23),
        zone=st.sampled_from(('UTC', 'Asia/Kathmandu', 'Pacific/Marquesas')),
    )
    def edit(self, starts, hour, zone):
        new = replace(self.versions[-1], starts=tuple(starts), hour=hour if starts else 0, zone=zone)
        fields = {'config_revision': self.revision, 'graph': new.graph(), 'timezone': zone}
        self.loop.run(self.flows.update_workflow(WORKSPACE, self.key, fields))
        self._saved(new)
        self._record('edit')

    @precondition(lambda self: len(self.versions) > 1)
    @rule(data=st.data())
    def restore(self, data):
        version = data.draw(st.integers(1, len(self.versions) - 1))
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
        key = data.draw(st.sampled_from(self.versions[-1].starts))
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


TestWorkflowScheduleHistory = pytest.mark.contract('semantic_schedule_history')(WorkflowSchedules.TestCase)
TestWorkflowScheduleHistory.settings = settings(semantic_examples, stateful_step_count=8)
