"""Check the journal, two editors and the next Agent query through Chat upgrades."""

import asyncio
from dataclasses import dataclass
from unittest.mock import patch

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from langbot.pkg.api.http.service.config_revision import ConfigConflict
from langbot.pkg.api.http.service.pipeline import PipelineService
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.test_pipeline_cutover import (
    RUNNER,
    WS,
    PipelineManager,
    PipelineMigrationService,
    _host,
    _legacy,
    _migrate,
    _next_plan,
    _session,
    migration,
)

pytestmark = pytest.mark.daily_semantic
CHATS = ('left', 'right')


async def reload_managers(env):
    env.svc = PipelineMigrationService(env.ap)
    env.ap.pipeline_mgr = PipelineManager(env.ap)
    await env.ap.pipeline_mgr.initialize()


@dataclass(frozen=True)
class Cutover:
    stages: tuple[str, str] = ('legacy', 'legacy')
    previous: str = 'start'

    def enabled(self, size):
        for i in range(size):
            stage = self.stages[i]
            if stage == 'legacy':
                yield Step('prepare failure', i)
                yield Step('publish failure', i)
                yield Step('upgrade', i)
            else:
                yield Step('stale preview', i)
                yield Step('stale settings', i)
                yield Step('stale bindings', i)
                if stage == 'active':
                    yield Step('edit bindings', i)
                elif stage != 'edited':
                    yield Step('retry', i)
        if self.previous not in ('start', 'reload'):
            yield Step('reload')

    def advance(self, step):
        action, slot = step
        stages = list(self.stages)
        if action in ('upgrade', 'retry'):
            stages[slot] = 'active'
        elif action == 'publish failure':
            stages[slot] = 'pending'
        elif action == 'edit bindings':
            stages[slot] = 'edited'
        elif action == 'reload':
            # A fresh manager loads committed rows even before explicit activation retry.
            stages = ['loaded' if s == 'pending' else s for s in stages]
        return Cutover(tuple(stages), action)


class ChatUpgrade(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.state = Cutover()
        self.sources = {'left': _legacy('a', ['b'], 'Left'), 'right': _legacy('b', ['a'], 'Right')}
        self.snapshots = {}
        self.loop = asyncio.Runner()
        self.host = _host(self.sources, ['Calendar'])
        try:
            self.env = self.loop.run(self.host.__aenter__())
            self.service = PipelineService(self.env.ap)
            self.previews = [self.loop.run(migration.selection(self.env, [key])) for key in CHATS]
            self.editors = [self.loop.run(self.service.get_pipeline(migration.context(), key)) for key in CHATS]
        except BaseException:
            self.teardown()
            raise

    def teardown(self):
        try:
            if hasattr(self, 'env'):
                self.loop.run(self.host.__aexit__(None, None, None))
        finally:
            self.loop.close()

    @rule(data=st.data())
    def operate(self, data):
        self.follow(data.draw(st.sampled_from(tuple(self.state.enabled(len(CHATS))))))

    def follow(self, step):
        assert step in self.state.enabled(len(CHATS))
        self.loop.run(self._apply(step))
        self.record(f'{self.state.previous} -> {step.action}')
        self.state = self.state.advance(step)

    async def _apply(self, step):
        action, slot = step
        env = self.env
        if action == 'reload':
            await reload_managers(env)
            return
        key = CHATS[slot]
        sessions = [_session(name) for name in CHATS] + [_session(key, migration.OTHER)]
        env.ap.sess_mgr.session_list = sessions
        if action in ('upgrade', 'retry'):
            assert await _migrate(env, key) == {key: 'migrated'}
        elif action in ('prepare failure', 'publish failure'):
            method = 'prepare_pipeline' if action == 'prepare failure' else 'publish_pipeline'
            with patch.object(env.ap.pipeline_mgr, method, side_effect=RuntimeError('offline')):
                expected = 'failed' if action == 'prepare failure' else 'activation_pending'
                assert await _migrate(env, key) == {key: expected}
        elif action == 'stale preview':
            with pytest.raises(migration.module().MigrationError, match='preview_stale'):
                await env.svc.execute(migration.context(), self.previews[slot])
        else:
            async with env.ap.persistence_mgr.tenant_scope(WS):
                await self._edit(action, key, self.editors[slot])
        assert [s.using_conversation is None for s in sessions] == [
            action in ('upgrade', 'retry') and i == slot for i in range(len(sessions))
        ]

    async def _edit(self, action, key, initial):
        ctx = migration.context()
        if action == 'edit bindings':
            live = await self.service.get_pipeline(ctx, key)
            await self.service.update_pipeline_extensions(
                ctx,
                key,
                [{'author': 'langbot-team', 'name': 'LocalAgent'}],
                enable_all_plugins=False,
                expected_revision=live['extensions_revision'],
            )
            return
        with pytest.raises(ConfigConflict):
            if action == 'stale settings':
                await self.service.update_pipeline(
                    ctx, key, {'name': 'old'}, expected_revision=initial['config_revision']
                )
            else:
                await self.service.update_pipeline_extensions(
                    ctx, key, [], enable_all_plugins=False, expected_revision=initial['extensions_revision']
                )

    @invariant()
    def consistent(self):
        self.loop.run(self._check())

    async def _check(self):
        configs, snapshots = await migration.rows(self.env)
        journal = {s['pipeline_uuid']: s for s in snapshots}
        assert len(journal) == len(snapshots) == sum(stage != 'legacy' for stage in self.state.stages)
        for key, stage in zip(CHATS, self.state.stages, strict=True):
            source = self.sources[key]
            if stage == 'legacy':
                assert configs[key] == source and key not in journal
                continue
            row = journal[key]
            assert row['uuid'] == self.snapshots.setdefault(key, row['uuid'])
            assert row['source_snapshot']['config'] == source
            assert row['state'] == ('activation_pending' if stage in ('pending', 'loaded') else 'active')
            legacy = source['ai']['local-agent']
            assert configs[key]['ai']['runner_config'][RUNNER]['model']['primary'] == legacy['model']
            if stage == 'pending':
                runtime = await self.env.ap.pipeline_mgr.get_pipeline_by_uuid(migration.context(), key)
                assert runtime.persisted_config == source
                continue
            plan = await _next_plan(self.env, key)
            assert (plan.binding.processor_id, plan.binding.runner_id, plan.event.workspace_id) == (key, RUNNER, WS)
            assert plan.binding.runner_config['prompt'] == [{'role': 'system', 'content': legacy['prompt']}]
            assert plan.binding.runner_config['model']['primary'] == legacy['model']
            assert plan.binding.resource_policy.allowed_kb_uuids == legacy['knowledge-bases']
            plugins = ['LocalAgent'] if stage == 'edited' else ['Calendar', 'LocalAgent']
            assert plan.bound_plugins == [f'langbot-team/{name}' for name in plugins]


def replay(path):
    observed = []
    machine = ChatUpgrade(observed.append)
    try:
        machine.consistent()
        for step in path:
            machine.follow(step)
            machine.consistent()
    finally:
        machine.teardown()
    return observed


@pytest.mark.contract('semantic_cutover_history')
@guided(
    'cutover',
    initial=Cutover(),
    size=len(CHATS),
    replay=replay,
    regression=(
        Step('publish failure', 0),
        Step('upgrade', 1),
        Step('reload'),
        Step('stale bindings', 0),
        Step('retry', 0),
        Step('stale settings', 0),
        Step('edit bindings', 1),
    ),
)
class TestCutoverHistory(ChatUpgrade.TestCase):
    settings = settings(semantic_examples, stateful_step_count=8)
