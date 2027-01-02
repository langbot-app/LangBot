"""Core only selects JuiceFS for a supported, empty assistant workspace."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.box.client import ActionRPCBoxClient
from langbot_plugin.box.errors import BoxAdmissionError, BoxValidationError

from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.agent.runner.run_context import run_context
from langbot.pkg.box.assistant import SandboxUnavailable
from langbot.pkg.box.checkpoints import WorkspaceCheckpoints
from langbot.pkg.box.connector import BoxRuntimeConnector
from langbot.pkg.box.service import BoxService
from tests.unit_tests.box.test_assistant_sandbox import SESSION, context
from tests.unit_tests.box.test_box_connector import make_app
from tests.utils.artifact_store import _artifact_store  # noqa: F401


@pytest.mark.parametrize(
    'extra, message',
    [
        ({'backend': 'e2b'}, 'Docker or nsjail'),
        ({'backend': 'host'}, 'Docker or nsjail'),
        ({'admission': {'required': True}}, 'self-hosted'),
        ({'assistant_workspace_checkpoints': True}, 'checkpoints'),
        ({'workspace_storage': {'provider': 'typo'}}, 'provider'),
        ({'workspace_storage': 'juicefs'}, 'provider'),
        ({'workspace_storage': {'provider': 'juicefs', 'host_path': '/data'}}, 'provider'),
        ({'workspace_storage': {'provider': 'juicefs', 'secret': 'do-not-echo'}}, 'provider'),
    ],
)
def test_storage_configuration_is_deployment_only(extra, message):
    ap = make_app(Mock())
    ap.instance_config.data['box'].update({'workspace_storage': {'provider': 'juicefs'}, **extra})
    with pytest.raises(BoxValidationError, match=message) as error:
        BoxRuntimeConnector(ap)
    assert 'do-not-echo' not in str(error.value)


def test_only_the_storage_provider_is_sent_to_the_runtime():
    ap = make_app(Mock())
    assert 'workspace_storage' not in BoxRuntimeConnector(ap)._filtered_box_config
    ap.instance_config.data['box']['workspace_storage'] = {'provider': 'juicefs'}
    assert BoxRuntimeConnector(ap)._filtered_box_config['workspace_storage'] == {'provider': 'juicefs'}
    ap.deployment.multi_workspace_enabled = True
    with pytest.raises(BoxValidationError, match='self-hosted'):
        BoxRuntimeConnector(ap)


@pytest.fixture
async def assistant(artifact_store):
    ctx = context('00000000-0000-0000-0000-000000000001')
    config = {'backend': 'docker', 'workspace_storage': {'provider': 'juicefs'}}
    ap = await artifact_store(SimpleNamespace(instance_config=SimpleNamespace(data={'box': config})), ctx)
    client = Mock(spec=ActionRPCBoxClient)
    client.supports_juicefs_workspace = True
    client.get_status.return_value = {
        'backend': {'name': 'docker', 'available': True},
        'features': ['durable_workspace', 'juicefs_workspace'],
    }
    client.get_backend_info.return_value = client.get_status.return_value['backend']
    client.create_session.return_value = dict(SESSION)
    client.get_session.return_value = dict(SESSION)
    client.get_sessions.return_value = [dict(SESSION)]
    client.get_durable_workspace.return_value = {'exists': True, 'awake': False}
    client.delete_durable_workspace.return_value = True
    service = BoxService(ap, client=client)
    service._available = True
    return service.assistant, ctx


@pytest.mark.parametrize('unsupported', ['old-sdk', 'old-runtime', 'e2b', 'host'])
async def test_incompatible_storage_never_falls_back_or_cleans_local_data(assistant, unsupported):
    sandbox, ctx = assistant
    client = sandbox.box.client
    if unsupported == 'old-sdk':
        del client.supports_juicefs_workspace
    elif unsupported == 'old-runtime':
        client.get_status.return_value['features'] = ['durable_workspace']
    else:
        client.get_status.return_value['backend']['name'] = unsupported
    unavailable = await sandbox.describe(ctx)
    if unsupported == 'old-sdk':
        client.get_status.assert_not_awaited()
    assert (
        unavailable['state']
        == {
            'old-sdk': 'outdated',
            'old-runtime': 'outdated',
            'e2b': 'backend_unavailable',
            'host': 'unsafe',
        }[unsupported]
    )
    with pytest.raises(SandboxUnavailable):
        await sandbox.call(ctx, 'exec', {'command': 'true'})
    with pytest.raises(SandboxUnavailable):
        await sandbox.reset(ctx)
    with pytest.raises(SandboxUnavailable):
        await sandbox.update(ctx, network=False)
    assert not await sandbox.cleanup_idle(ctx)
    client.create_session.assert_not_awaited()
    client.get_durable_workspace.assert_not_awaited()
    client.delete_durable_workspace.assert_not_awaited()
    client.delete_session.assert_not_awaited()


async def test_old_checkpoint_survives_activation_reset_and_retention(assistant, tmp_path):
    from langbot_plugin.box import workspace_checkpoint as codec

    sandbox, ctx = assistant
    execution = ExecutionContext.from_request(ctx)
    store = WorkspaceCheckpoints(sandbox.ap)
    folder = tmp_path / 'old'
    folder.mkdir()
    (folder / 'note').write_bytes(b'original')
    archive = codec.capture(folder, set(), 65536, 65536, 20)
    await store.save(execution, SimpleNamespace(workspace_quota_mb=1), AsyncMock(return_value=('writer', archive)))
    before, head = await store.current(execution)
    await sandbox._set_last_used(ctx.workspace_uuid, dt.datetime.now(dt.UTC) - dt.timedelta(days=60))
    assert 'checkpoint' in (await sandbox.describe(ctx))['reason']
    with pytest.raises(SandboxUnavailable):
        await sandbox.call(ctx, 'exec', {'command': 'true'})
    with pytest.raises(SandboxUnavailable):
        await sandbox.reset(ctx)
    assert not await sandbox.cleanup_idle(ctx)
    sandbox.box.client.create_session.assert_not_awaited()
    sandbox.box.client.delete_durable_workspace.assert_not_awaited()
    assert (await store.current(execution))[0] == before
    assert await store.store.get(execution, next(iter(head['blobs'].values())), max_bytes=64) == b'original'

    # An explicit reset on the old provider leaves an empty writer fence.
    assert await store.clear(execution, 'writer', AsyncMock(return_value=True))
    fence = await store.current(execution)
    assert (await sandbox.reset(ctx))['state'] == 'ready'
    assert await store.current(execution) == fence


async def test_juicefs_uses_normal_durable_binding_and_idle_delete(assistant):
    sandbox, ctx = assistant
    async with sandbox._opened(ctx) as query:
        assert run_context(query).box.binding.spec['durable_workspace'] == 'assistant'
        sandbox.box.client.get_session.assert_awaited_once()
        sandbox.box.client.get_sessions.assert_not_awaited()
    client = sandbox.box.client
    spec = client.create_session.await_args.args[0]
    assert spec.host_path is None and spec.durable_workspace == 'assistant'
    assert await sandbox.cleanup_idle(ctx, now=dt.datetime.now(dt.UTC) + dt.timedelta(days=60))
    assert client.delete_durable_workspace.await_args.kwargs['only_if_asleep'] is True


async def test_juicefs_does_not_change_transient_box_backend_or_mounts(assistant):
    sandbox, ctx = assistant
    service = sandbox.box
    await service.create_session(
        ctx, {'session_id': 'temporary'}, selected_backend='e2b', selected_e2b_config={}, selected_limits={}
    )
    spec = service.client.create_session.await_args.args[0]
    assert spec.backend == 'e2b' and spec.host_path is None and spec.durable_workspace is None
    with pytest.raises(BoxAdmissionError, match='Host filesystem mounts'):
        await service.create_session(ctx, {'session_id': 'temporary', 'host_path': '/tmp'})


@pytest.mark.parametrize('provider', [None, 'local'])
async def test_a_juicefs_runtime_cannot_substitute_for_a_local_workspace(assistant, provider):
    sandbox, ctx = assistant
    config = sandbox.ap.instance_config.data['box']
    if provider is None:
        del config['workspace_storage']
    else:
        config['workspace_storage'] = {'provider': provider}
    status = await sandbox.describe(ctx)
    assert status['state'] == 'backend_unavailable' and 'local' in status['reason']
    with pytest.raises(SandboxUnavailable):
        await sandbox.reset(ctx)
    with pytest.raises(SandboxUnavailable):
        await sandbox.call(ctx, 'exec', {'command': 'true'})
    assert not await sandbox.cleanup_idle(ctx)
    with pytest.raises(SandboxUnavailable):
        await sandbox.update(ctx, network=False)
    client = sandbox.box.client
    client.get_durable_workspace.assert_not_awaited()
    client.create_session.assert_not_awaited()
    client.delete_durable_workspace.assert_not_awaited()
    client.delete_session.assert_not_awaited()


@pytest.mark.parametrize(('quota_mb', 'expected_mb'), [(64, 64), (4096, 2048)])
async def test_unopened_juicefs_workspace_reports_the_lower_quota(assistant, quota_mb, expected_mb):
    sandbox, ctx = assistant
    sandbox.box.client.get_durable_workspace.return_value = {'exists': False, 'quota_bytes': quota_mb * 1024**2}
    assert (await sandbox.describe(ctx))['quota_bytes'] == expected_mb * 1024**2
    sandbox.box.client.create_session.assert_not_awaited()


async def test_newer_core_use_prevents_retention_delete(assistant, monkeypatch):
    sandbox, ctx = assistant
    now = dt.datetime.now(dt.UTC)
    await sandbox._set_last_used(ctx.workspace_uuid, now - dt.timedelta(days=31))
    original = sandbox._delete_workspace

    async def newer_use(*args, **kwargs):
        # A second Core recorded activity after this sweep read the old timestamp.
        await sandbox._set_last_used(ctx.workspace_uuid, now)
        return await original(*args, **kwargs)

    monkeypatch.setattr(sandbox, '_delete_workspace', newer_use)
    assert not await sandbox.cleanup_idle(ctx, now=now)
    assert await sandbox.last_used(ctx.workspace_uuid) == now
    sandbox.box.client.delete_durable_workspace.assert_not_awaited()


async def test_busy_runtime_rolls_back_the_idle_claim(assistant):
    sandbox, ctx = assistant
    now = dt.datetime.now(dt.UTC)
    original = now - dt.timedelta(days=31)
    await sandbox._set_last_used(ctx.workspace_uuid, original)
    sandbox.box.client.delete_durable_workspace.return_value = False
    assert not await sandbox.cleanup_idle(ctx, now=now)
    assert await sandbox.last_used(ctx.workspace_uuid) == original


async def test_successful_retention_preserves_a_subsequent_use(assistant, monkeypatch):
    sandbox, ctx = assistant
    now = dt.datetime.now(dt.UTC)
    await sandbox._set_last_used(ctx.workspace_uuid, now - dt.timedelta(days=31))
    original = sandbox._delete_workspace

    async def used_after_delete(*args, **kwargs):
        assert await original(*args, **kwargs)
        assert await sandbox.last_used(ctx.workspace_uuid) is None
        await sandbox._set_last_used(ctx.workspace_uuid, now)
        return True

    monkeypatch.setattr(sandbox, '_delete_workspace', used_after_delete)
    assert await sandbox.cleanup_idle(ctx, now=now)
    assert await sandbox.last_used(ctx.workspace_uuid) == now


async def test_default_local_update_still_stops_the_session_before_describing(assistant):
    sandbox, ctx = assistant
    del sandbox.ap.instance_config.data['box']['workspace_storage']
    client = sandbox.box.client
    client.get_status.return_value['features'] = ['durable_workspace']
    status = await sandbox.update(ctx, enabled=False)
    assert status['state'] == 'off'
    client.get_status.assert_awaited_once()
    client.delete_session.assert_awaited_once()
