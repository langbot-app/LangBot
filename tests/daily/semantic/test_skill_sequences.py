"""Keep running agents on their own publications as a Skill changes in the workspace."""

import asyncio
from contextlib import asynccontextmanager, ExitStack
from dataclasses import dataclass
import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest
import sqlalchemy as sa

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.api.http.service.skill import SkillService
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.skill import SkillRegistry, SkillVersion
from langbot.pkg.provider.tools.loaders.skill_authoring import SkillToolLoader
from langbot.pkg.skill.manager import SkillManager
from langbot.pkg.skill.repository import SkillRepository, SkillRevisionConflictError
from langbot.pkg.utils import execution_lease
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.test_skill_history import _entry
from tests.daily.semantic.test_task_publication import OWNER, _replica
from tests.unit_tests.test_skill_repository import _zip_files

pytestmark = pytest.mark.daily_semantic
EXECUTION = ExecutionContext.from_request(OWNER)
PATH = 'references/current.txt'


def _package(text):
    return _zip_files({'SKILL.md': _entry(), PATH: text})


@asynccontextmanager
async def _catalog(root, *, initialize=False):
    async with _replica(root, [], initialize=initialize) as service:
        ap = service.ap
        if initialize:
            async with service.repository.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all, tables=[SkillRegistry.__table__, SkillVersion.__table__])
        ap.instance_config.data['skills'] = {'persistence': 'database', 'root': root}
        ap.skill_repository = SkillRepository(ap)
        ap.skill_mgr = SkillManager(ap)
        await ap.skill_mgr.reload_skills(EXECUTION)
        # An independent store must not reuse another example's lease registration.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(execution_lease, '_scope_used_at', {})
            patch.setattr(execution_lease, '_scope_written_at', {})
            yield SkillService(ap)


async def _agent_read(service, run_id, *, start=False):
    ledger = RunLedgerStore(service.ap.persistence_mgr.get_db_engine())
    if start:
        await ledger.create_run(
            run_id=run_id,
            runner_id='reader',
            event_id=run_id,
            binding_id=None,
            workspace_id=OWNER.workspace_uuid,
            conversation_id='shared',
        )
    # A fresh query has to recover the first activation from the host ledger.
    query = SimpleNamespace(
        instance_uuid=OWNER.instance_uuid,
        workspace_uuid=OWNER.workspace_uuid,
        placement_generation=OWNER.placement_generation,
        _execution_context=EXECUTION,
        _agent_run_session={'run_id': run_id},
        variables={'_pipeline_bound_skills': ['packet']},
    )
    loader = SkillToolLoader(service.ap)
    activation = await loader.invoke_tool('activate', {'skill_name': 'packet'}, query)
    result = await loader.invoke_tool('read_skill_resource', {'skill_name': 'packet', 'path': PATH}, query)
    assert result['artifact']['source'] == 'skill_resource'
    assert result['revision'] == activation['revision']
    return result['revision'], result['content']


@dataclass(frozen=True)
class Publication:
    current: bool = False
    pinned: bool = False
    preview: str | None = None
    previous: str = 'start'

    def enabled(self, size):
        if self.current:
            for action in ('activate', 'preview', 'edit', 'delete'):
                yield Step(action)
            if self.preview:
                yield Step(self.preview)
        else:
            yield Step('install')
        if self.pinned:
            yield Step('read pin')
        if self.previous not in ('start', 'restart'):
            yield Step('restart')

    def advance(self, step):
        action = step.action
        pending = self.preview
        if action == 'preview':
            pending = 'publish'
        elif action in ('publish', 'stale preview'):
            pending = None
        elif pending and action in ('edit', 'delete'):
            pending = 'stale preview'
        installed = action == 'install' or (self.current and action != 'delete')
        return Publication(installed, self.pinned or action == 'activate', pending, action)


class Publications(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.state = Publication()
        self.versions = {}
        self.pins = {}
        self.current = self.preview = None
        self.serial = 0
        self.resources = ExitStack()
        try:
            self.root = self.resources.enter_context(TemporaryDirectory())
            self.loop = self.resources.enter_context(asyncio.Runner())
            self._open(initialize=True)
        except BaseException:
            self.resources.close()
            raise

    def _open(self, *, initialize=False):
        self.catalog = _catalog(self.root, initialize=initialize)
        self.service = self.loop.run(self.catalog.__aenter__())

    def teardown(self):
        with self.resources:
            self.loop.run(self.catalog.__aexit__(None, None, None))

    @rule(data=st.data())
    def change(self, data):
        step = data.draw(st.sampled_from(tuple(self.state.enabled(1))))
        value = (
            data.draw(st.sampled_from(('guide', '使用说明', 'new text')))
            if step.action in ('install', 'preview', 'edit')
            else ''
        )
        self.apply(step, value)

    def apply(self, step, value):
        assert step in self.state.enabled(1)
        self.serial += 1
        if step.action == 'restart':
            self.loop.run(self.catalog.__aexit__(None, None, None))
            self._open()
        else:
            self.loop.run(self._change(step.action, f'{self.serial} {value}'))
        self.record(f'{self.state.previous} -> {step.action}')
        self.state = self.state.advance(step)

    async def _change(self, action, text):
        if action == 'activate':
            run = f'run-{self.serial}'
            expected = (self.current, self.versions[self.current])
            assert await _agent_read(self.service, run, start=True) == expected
            self.pins[run] = expected
        elif action == 'read pin':
            run = next(iter(self.pins))
            assert await _agent_read(self.service, run) == self.pins[run]
        elif action == 'delete':
            await self.service.delete_skill(OWNER, 'packet')
            self.current = None
        elif action == 'preview':
            plan = await self.service.preview_skill_package(OWNER, 'packet', _package(text), self.current)
            assert plan['changes'] == {'added': [], 'modified': [PATH], 'deleted': []}
            self.preview = (self.current, text, plan['proposed_revision'])
        elif action == 'stale preview':
            base, original, _ = self.preview
            with pytest.raises(SkillRevisionConflictError):
                await self.service.publish_skill_package(OWNER, 'packet', _package(original), base)
            self.preview = None
        else:
            if action == 'install':
                skill = await self.service.import_skill_zip(OWNER, file_bytes=_package(text), data={})
            elif action == 'edit':
                skill = await self.service.write_skill_file(OWNER, 'packet', PATH, text, base_revision=self.current)
            else:
                assert action == 'publish'
                base, text, revision = self.preview
                plan = await self.service.publish_skill_package(OWNER, 'packet', _package(text), base)
                skill = plan['skill']
                assert skill['revision'] == revision
                self.preview = None
            self.current = skill['revision']
            assert self.current not in self.versions
            self.versions[self.current] = text

    @invariant()
    def check_catalog(self):
        self.loop.run(self._check())

    async def _check(self):
        ap = self.service.ap
        assert self.state.current == bool(self.current)
        assert self.state.pinned == bool(self.pins)
        expected = {'packet': self.current} if self.current else {}
        assert {name: s['revision'] for name, s in ap.skill_mgr.get_skills(EXECUTION).items()} == expected
        assert {s['name']: s['revision'] for s in await self.service.list_skills(OWNER)} == expected
        retained = await ap.persistence_mgr.execute_async(sa.select(SkillVersion.revision))
        assert set(retained.scalars()) == self.versions.keys()
        pins = await ap.persistence_mgr.execute_async(sa.select(AgentRun.run_id, AgentRun.metadata_json))
        assert {run: json.loads(meta)['activated_skills']['packet'] for run, meta in pins} == {
            run: revision for run, (revision, _) in self.pins.items()
        }
        if self.current:
            resource = await ap.skill_repository.read_skill_resource(EXECUTION, 'packet', PATH)
            assert (resource['revision'], resource['content']) == (self.current, self.versions[self.current])


def replay(path):
    seen = []
    machine = Publications(seen.append)
    try:
        machine.check_catalog()
        for step in path:
            machine.apply(step, 'guide')
            machine.check_catalog()
    finally:
        machine.teardown()
    return seen


@pytest.mark.contract('semantic_skill_sequences')
@guided(
    'skills',
    initial=Publication(),
    replay=replay,
    regression=tuple(
        Step(action)
        for action in ('install', 'activate', 'preview', 'delete', 'install', 'stale preview', 'restart', 'read pin')
    ),
)
class TestSkillSequences(Publications.TestCase):
    settings = settings(semantic_examples, stateful_step_count=8)
