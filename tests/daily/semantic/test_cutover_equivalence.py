"""Reversed Chat upgrades and delayed publication preserve both Agents' resource views."""

from unittest.mock import patch

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_cutover_history import CHATS, reload_managers
from tests.daily.semantic.test_pipeline_cutover import (
    WS,
    KnowledgeBase,
    _host,
    _legacy,
    _migrate,
    _next_plan,
    migration,
    prompts,
)

pytestmark = pytest.mark.daily_semantic


async def _upgrade(sources, plugins, *, delayed):
    async with _host(sources, plugins) as env:
        if delayed:
            with patch.object(env.ap.pipeline_mgr, 'publish_pipeline', side_effect=RuntimeError('offline')):
                assert await _migrate(env, 'right') == {'right': 'activation_pending'}
            assert await _migrate(env, 'left') == {'left': 'migrated'}
            async with env.engine.begin() as conn:
                await conn.execute(sa.insert(KnowledgeBase).values(uuid='gone', workspace_uuid=WS, name='Restored'))
            await reload_managers(env)
            assert await _migrate(env, 'right') == {'right': 'migrated'}
        else:
            assert await _migrate(env, *CHATS) == {key: 'migrated' for key in CHATS}
        configs, backups = await migration.rows(env)
        assert len(backups) == len(CHATS)
        assert {row['pipeline_uuid']: row['source_snapshot']['config'] for row in backups} == sources
        assert all(row['state'] == 'active' for row in backups)
        views = {}
        for key in CHATS:
            plan = await _next_plan(env, key)
            binding = plan.binding
            views[key] = (
                binding.processor_id,
                binding.runner_config,
                binding.resource_policy.allowed_kb_uuids,
                plan.bound_plugins,
            )
        return configs, views


@pytest.mark.contract('semantic_cutover_equivalence')
@semantic_examples
@given(
    prompt=prompts,
    libraries=st.lists(st.sampled_from(['a', 'b']), unique=True),
    plugins=st.lists(st.sampled_from(['LocalAgent', 'Other']), unique=True),
)
@example(prompt='切换', libraries=['b', 'a'], plugins=['Other'])
async def test_split_upgrade_with_reappearing_resources_matches_batch_publication(prompt, libraries, plugins):
    sources = {
        'left': _legacy('a', ['a'], 'First'),
        'right': _legacy('b', ['gone', *libraries], prompt),
    }
    direct = await _upgrade(sources, plugins, delayed=False)
    for key, (processor, config, allowed, bound) in direct[1].items():
        legacy = sources[key]['ai']['local-agent']
        assert processor == key
        assert config['model']['primary'] == legacy['model']
        assert config['prompt'] == [{'role': 'system', 'content': legacy['prompt']}]
        assert allowed == (libraries if key == 'right' else ['a'])
        assert bound == [f'langbot-team/{name}' for name in dict.fromkeys([*plugins, 'LocalAgent'])]
    assert await _upgrade(sources, plugins, delayed=True) == direct
