"""Private Agent directory counts and idle cleanup with a real tenant database."""

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.box.errors import BoxValidationError

from langbot.pkg.box.agent_retention import cleanup_idle_agent_directories, reserve_agent_directory
from langbot.pkg.box.connector import _filter_config_for_runtime, _get_box_config
from tests.unit_tests.box.test_assistant_sandbox import context
from tests.utils.artifact_store import _artifact_store  # noqa: F401

_A = 'agent-' + 'a' * 26
_B = 'agent-' + 'b' * 26


@pytest.fixture
async def provisioned(artifact_store):
    ctx = context('00000000-0000-0000-0000-000000000001')
    config = {'agent_workspaces': {'enabled': True, 'max_directories': 1, 'retention_days': 1}}
    ap = await artifact_store(SimpleNamespace(instance_config=SimpleNamespace(data={'box': config})), ctx)
    client = SimpleNamespace(
        get_durable_workspace=AsyncMock(return_value={'exists': True, 'awake': False}),
        delete_durable_workspace=AsyncMock(return_value=True),
    )
    box = SimpleNamespace(
        ap=ap,
        client=client,
        require_workspace_sandbox=AsyncMock(return_value=ctx),
        get_status=AsyncMock(return_value={'features': ['agent_workspace_turn']}),
        resolve_workspace_selection=AsyncMock(return_value={'backend': 'docker'}),
        _action_context=lambda context: context,
        _workspace_backend_payload=lambda data, selection: data,
        build_spec=lambda data: SimpleNamespace(**data),
        assistant=SimpleNamespace(_quota=AsyncMock(return_value=64)),
    )
    return box, ctx, config['agent_workspaces']


@pytest.mark.parametrize(
    'settings', [1, {'enabled': 'false'}, {'max_directories': 0}, {'retention_days': -1}, {'path': '/tmp'}]
)
def test_policy_is_validated_and_never_forwarded(settings):
    config = {'agent_workspaces': settings}
    ap = SimpleNamespace(instance_config=SimpleNamespace(data={'box': config}))
    with pytest.raises(BoxValidationError, match='agent_workspaces'):
        _get_box_config(ap)
    assert 'agent_workspaces' not in _filter_config_for_runtime(config)


async def test_directory_limit_and_retention(provisioned):
    box, ctx, policy = provisioned
    now = dt.datetime.now(dt.UTC) + dt.timedelta(days=2)
    await reserve_agent_directory(box, ctx, _A, 'docker')
    await reserve_agent_directory(box, ctx, _A, 'docker')
    with pytest.raises(BoxValidationError, match='limit'):
        await reserve_agent_directory(box, ctx, _B, 'docker')
    assert not await cleanup_idle_agent_directories(box, ctx)
    policy['retention_days'] = 0
    assert not await cleanup_idle_agent_directories(box, ctx, now=now)
    policy['retention_days'] = 1
    box.client.get_durable_workspace.return_value = {'awake': True}
    assert not await cleanup_idle_agent_directories(box, ctx, now=now)
    box.client.delete_durable_workspace.assert_not_awaited()
    box.client.get_durable_workspace.return_value = {'exists': True}
    box.client.delete_durable_workspace.return_value = False
    assert not await cleanup_idle_agent_directories(box, ctx, now=now)
    box.client.delete_durable_workspace.return_value = True
    assert await cleanup_idle_agent_directories(box, ctx, now=now) == 1
    args = box.client.delete_durable_workspace.await_args
    assert args.args[0].durable_workspace == _A and args.kwargs['only_if_asleep']
    await reserve_agent_directory(box, ctx, _B, 'docker')


async def test_busy_batch_does_not_starve_sleeping_directories(provisioned):
    box, ctx, policy = provisioned
    names = [f'agent-{n:026x}' for n in range(17)]
    policy['max_directories'] = len(names)
    for name in names:
        await reserve_agent_directory(box, ctx, name, 'docker')

    box.client.get_durable_workspace.side_effect = lambda name, **kwargs: {'exists': True, 'awake': name != names[-1]}
    now = dt.datetime.now(dt.UTC) + dt.timedelta(days=2)
    assert await cleanup_idle_agent_directories(box, ctx, now=now) == 0
    assert box.client.get_durable_workspace.await_count == 16
    assert await cleanup_idle_agent_directories(box, ctx, now=now + dt.timedelta(hours=1)) == 1
    assert box.client.delete_durable_workspace.await_args.args[0].durable_workspace == names[-1]
    await reserve_agent_directory(box, ctx, _A, 'docker')


async def test_inflight_delete_reserves_slot_and_blocks_reopen(provisioned):
    box, ctx, _ = provisioned
    now = dt.datetime.now(dt.UTC) + dt.timedelta(days=2)
    await reserve_agent_directory(box, ctx, _A, 'docker')
    entered, release = asyncio.Event(), asyncio.Event()

    async def delete(*args, **kwargs):
        entered.set()
        await release.wait()
        raise OSError('temporary')

    box.client.delete_durable_workspace.side_effect = delete
    task = asyncio.create_task(cleanup_idle_agent_directories(box, ctx, now=now))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        with pytest.raises(BoxValidationError, match='retired'):
            await reserve_agent_directory(box, ctx, _A, 'docker')
        with pytest.raises(BoxValidationError, match='limit'):
            await reserve_agent_directory(box, ctx, _B, 'docker')
    finally:
        release.set()
    assert await task == 0
    with pytest.raises(BoxValidationError, match='retired'):
        await reserve_agent_directory(box, ctx, _A, 'docker')
    now += dt.timedelta(hours=2)
    box.client.get_durable_workspace.return_value = {'exists': False}
    assert await cleanup_idle_agent_directories(box, ctx, now=now) == 1
    assert box.client.delete_durable_workspace.await_count == 1


async def test_missing_feature_and_storage_mismatch_do_not_delete(provisioned):
    box, ctx, _ = provisioned
    await reserve_agent_directory(box, ctx, _A, 'docker')
    for features in ([], ['agent_workspace_turn', 'juicefs_workspace']):
        box.get_status.return_value = {'features': features}
        assert not await cleanup_idle_agent_directories(box, ctx, now=dt.datetime.now(dt.UTC) + dt.timedelta(days=2))
    box.client.get_durable_workspace.assert_not_awaited()
    box.client.delete_durable_workspace.assert_not_awaited()


async def test_opensandbox_cleanup_requires_matching_runtime_and_inactive_owner(provisioned):
    box, ctx, _ = provisioned
    box.ap.instance_config.data['box'].update(
        backend='opensandbox',
        local={'profile': 'network_extended'},
        workspace_storage={'provider': 'opensandbox'},
    )
    box.resolve_workspace_selection.return_value = {'backend': 'opensandbox'}
    await reserve_agent_directory(box, ctx, _A, 'opensandbox')
    with pytest.raises(BoxValidationError):
        await reserve_agent_directory(box, ctx, _A, 'docker')
    now = dt.datetime.now(dt.UTC) + dt.timedelta(days=2)
    assert not await cleanup_idle_agent_directories(box, ctx, now=now)
    box.client.get_durable_workspace.assert_not_awaited()
    box.get_status.return_value['features'].append('opensandbox_workspace')
    box.client.get_durable_workspace.return_value['awake'] = True
    assert not await cleanup_idle_agent_directories(box, ctx, now=now)
    box.client.delete_durable_workspace.assert_not_awaited()
    box.client.get_durable_workspace.return_value['awake'] = False
    assert await cleanup_idle_agent_directories(box, ctx, now=now) == 1
    assert box.client.delete_durable_workspace.await_args.kwargs['only_if_asleep']
    await reserve_agent_directory(box, ctx, _B, 'opensandbox')
