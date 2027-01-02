"""Managed assistant files through Core, ContentStore and authenticated Box RPC."""

import hashlib
import datetime
import logging
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.box import managed_files
from langbot_plugin.box.client import parse_file_request
from langbot_plugin.box.errors import BoxSessionNotFoundError, BoxValidationError
from langbot_plugin.box.opensandbox_backend import OpenSandboxBackend
from langbot_plugin.box.opensandbox_managed import connection_id
from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV

from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.application.assistant_operations import SandboxVersions
from langbot.pkg.box.checkpoints import WorkspaceCheckpoints
from langbot.pkg.box.service import BoxService
from langbot.pkg.cloud.entitlements import EntitlementResolver
from langbot.pkg.cloud.sandbox_config import CloudSandboxConfigSnapshot
from tests.utils.artifact_store import _artifact_store  # noqa: F401

from tests.unit_tests.box.test_cloud_sandbox_billing import (
    _CONTEXT,
    _entitlement_snapshot,
    _opensandbox_config,
    mock_open_account,  # noqa: F401
)
from tests.unit_tests.box.test_workspace_checkpoints import endpoint


def request_context():
    return RequestContext(
        instance_uuid=_CONTEXT.instance_uuid,
        placement_generation=_CONTEXT.placement_generation,
        entitlement_revision=_CONTEXT.entitlement_revision,
        request_id='workspace-files',
        auth_type='user-token',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='operator'),
        workspace=WorkspaceContext(_CONTEXT.workspace_uuid, 'member', 'owner', frozenset()),
    )


@pytest.fixture
async def managed_project(mock_open_account, monkeypatch, tmp_path, artifact_store):  # noqa: F811
    if os.name != 'posix':
        pytest.skip('Managed workspace storage requires POSIX')

    # Use real file IO on test-only directories. No live provider, loop device or mount is needed.
    def slot(self, number):
        path = self.pool / str(number)
        path.mkdir(parents=True, exist_ok=True)
        return path

    pool = tmp_path / 'pool'
    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path / 'packets'))
    monkeypatch.setenv('LANGBOT_MANAGED_WORKSPACE_POOL', str(pool))
    monkeypatch.setattr(managed_files.ManagedFiles, '_slot', slot)
    if os.geteuid():
        monkeypatch.setattr(managed_files, 'WORKSPACE_UID', os.geteuid())
    config = {**_opensandbox_config(), 'assistant_workspace_checkpoints': True}
    logger = logging.getLogger('test.managed.checkpoint')
    backend = OpenSandboxBackend(logger)
    snapshot = CloudSandboxConfigSnapshot(
        instance_uuid=_CONTEXT.instance_uuid,
        revision=17,
        backend='opensandbox',
        enabled=True,
        connection_id=connection_id(backend._connection(), backend.image),
        memory_mb_per_vcpu=1024,
    )
    provider = SimpleNamespace(get_workspace_entitlement=AsyncMock(return_value=_entitlement_snapshot()))
    app = SimpleNamespace(
        logger=logger,
        deployment=SimpleNamespace(multi_workspace_enabled=True),
        instance_config=SimpleNamespace(data={'box': config}),
        directory_projection_service=SimpleNamespace(require_ready=Mock()),
        entitlement_resolver=EntitlementResolver(_CONTEXT.instance_uuid, provider),
        cloud_sandbox_config_service=SimpleNamespace(
            get_config=lambda: snapshot, get_balance=AsyncMock(return_value=10000)
        ),
        cloud_usage_reporter=SimpleNamespace(report_usage_events=AsyncMock(return_value={'accepted': 1})),
    )
    await artifact_store(app, _CONTEXT)
    context = request_context()
    async with endpoint(tmp_path / 'box', context, backend=backend, config=config) as client:
        service = BoxService(app, client=client)
        await service.initialize()
        try:
            yield service, pool, context
        finally:
            await service.shutdown()


async def test_clean_managed_status_does_not_request_a_second_file_grant(managed_project, monkeypatch):
    service, _, context = managed_project
    grant = AsyncMock(wraps=service.require_workspace_sandbox)
    monkeypatch.setattr(service, 'require_workspace_sandbox', grant)
    state = await service.assistant.describe(context)
    assert state['managed_workspace_checkpoints'] and 'checkpoint_status' not in state
    grant.assert_awaited_once_with(context)


async def test_managed_checkpoint_quota_is_distinct_from_pool_capacity(managed_project):
    service, pool, context = managed_project
    assistant = service.assistant
    state = await assistant.describe(context)
    assert state['quota_bytes'] == managed_files.QUOTA_MB * 1024**2
    assert state['checkpoint_quota_bytes'] == 32 * 1024**2
    service.ap.instance_config.data['box']['workspace_limit_caps'] = {'workspace_quota_mb': 1}
    assert (await assistant.describe(context))['checkpoint_quota_bytes'] == 1024**2

    async with assistant.turn(), assistant._opened(context):
        (directory,) = (pool / '0').iterdir()
        (directory / 'a').write_bytes(b'a' * (512 * 1024))
        (directory / 'b').write_bytes(b'b' * (512 * 1024))
    store = WorkspaceCheckpoints(service.ap)
    _, saved = await store.current(context)
    assert sum(entry['size'] for entry in saved['entries']) == 1024**2
    async with assistant.turn(), assistant._opened(context):
        (directory / 'extra').write_bytes(b'x')
    assert (await assistant.describe(context))['checkpoint_status'] == 'unsaved'
    _, pending = await store.current(context)
    assert pending['revision'] == saved['revision']
    assert (directory / 'extra').read_bytes() == b'x'


async def test_managed_turn_preserves_project_across_file_pool_eviction(managed_project, monkeypatch):
    service, pool, context = managed_project
    client, app = service.client, service.ap
    assistant = service.assistant
    action = service.action_context(context)
    store = WorkspaceCheckpoints(app)
    assert (await assistant.describe(context))['managed_workspace_checkpoints']
    async with assistant.turn():
        async with assistant._opened(context):
            (first,) = (pool / '0').iterdir()
            (first / 'note.txt').write_bytes(b'project bytes')
            assert (await client.get_status(action))['capacity']['used'] == 1
    assert (await client.get_status(action))['capacity']['used'] == 0
    _, head = await store.current(context)
    assert head['entries'][0]['sha256'] == hashlib.sha256(b'project bytes').hexdigest()
    view = await assistant.versions(context, SandboxVersions(action='list'))
    assert not view['atomic_checkout']
    assert {'read', 'search', 'diff'} <= set(view['actions'])
    assert not {'write', 'edit'} & set(view['actions'])
    with monkeypatch.context() as patch:
        read = AsyncMock(side_effect=AssertionError('unsupported edit fetched file contents'))
        patch.setattr(store.store, 'get', read)
        with pytest.raises(BoxValidationError, match='Editing is unavailable'):
            await assistant.versions(
                context,
                SandboxVersions(
                    action='edit',
                    expected_revision=view['revision'],
                    path='note.txt',
                    text='project',
                    replacement='new',
                ),
            )
        read.assert_not_awaited()
    hits = await assistant.versions(
        context, SandboxVersions(action='search', version=view['branches']['main'], path='note.txt', text='project')
    )
    assert hits == {'lines': [1], 'truncated': False}
    assert (await client.get_status(action))['capacity']['used'] == 0
    with pytest.raises(BoxValidationError, match='Managed OpenSandbox'):
        await assistant.versions(context, SandboxVersions(action='load', expected_revision=view['revision'], roots=[]))
    # Simulate losing just the Runtime cache, not a user-initiated project reset.
    await client.managed_assistant_files(action, reset=True)
    assert not first.exists()
    async with assistant.turn():
        async with assistant._opened(context):
            (restored,) = (pool / '0').iterdir()
            assert restored != first
            assert (restored / 'note.txt').read_bytes() == b'project bytes'
    assert (await client.get_status(action))['capacity']['used'] == 0
    expired = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=31)
    assert not await assistant.cleanup_idle(context, now=expired)
    assert (restored / 'note.txt').read_bytes() == b'project bytes'
    # A disabled capture policy must still forget old snapshots on explicit reset.
    app.instance_config.data['box']['assistant_workspace_checkpoints'] = False
    await assistant.reset(context)
    app.instance_config.data['box']['assistant_workspace_checkpoints'] = True
    assert not restored.exists()
    _, cleared = await store.current(context)
    assert cleared['entries'] == [] and cleared['blobs'] == {}
    async with assistant.turn(), assistant._opened(context):
        (fresh,) = (pool / '0').iterdir()
        assert not (fresh / 'note.txt').exists()


@pytest.mark.parametrize('existing', [False, True])
async def test_failed_capture_never_replays_stale_files_after_eviction(managed_project, monkeypatch, existing):
    service, pool, context = managed_project
    assistant = service.assistant
    store = WorkspaceCheckpoints(service.ap)
    if existing:
        async with assistant.turn():
            async with assistant._opened(context):
                (directory,) = (pool / '0').iterdir()
                (directory / 'file').write_bytes(b'saved')
    save = AsyncMock(side_effect=OSError('storage offline'))
    with monkeypatch.context() as patch:
        patch.setattr(WorkspaceCheckpoints, 'save', save)
        async with assistant.turn():
            async with assistant._opened(context):
                (directory,) = (pool / '0').iterdir()
                (directory / 'file').write_bytes(b'newer')
    assert save.await_count == 2
    assert (await assistant.describe(context))['checkpoint_status'] == 'unsaved'
    _, pending = await store.current(context)
    assert pending['pending_files'] and ('revision' in pending) is existing
    if existing:
        assert (await assistant.versions(context, SandboxVersions(action='list')))['unsaved_changes']
    else:
        with pytest.raises(BoxValidationError, match='Save a checkpoint'):
            await assistant.versions(context, SandboxVersions(action='list'))
    assert (directory / 'file').read_bytes() == b'newer'
    action = service.action_context(context)
    await service.client.managed_assistant_files(action, reset=True)
    assert (await assistant.describe(context))['checkpoint_status'] == 'recovery_required'
    with pytest.raises(BoxValidationError, match='Unsaved workspace files'):
        async with assistant.turn(), assistant._opened(context):
            pytest.fail('A previous snapshot must not silently replace an unsaved project')
    assert (await service.client.get_status(action))['capacity']['used'] == 0
    if existing:
        await assistant.checkpoint(context, restore=True)
        (restored,) = (pool / '0').iterdir()
        assert (restored / 'file').read_bytes() == b'saved'
    else:
        with pytest.raises(BoxValidationError, match='No checkpoint'):
            await assistant.checkpoint(context, restore=True)
        await assistant.reset(context)
    assert 'pending_files' not in (await store.current(context))[1]


@pytest.mark.parametrize('fault', ['before_commit', 'after_commit', 'release_ack'])
async def test_retry_checks_publication_before_repeating_save(managed_project, monkeypatch, fault):
    service, pool, context = managed_project
    save = WorkspaceCheckpoints.save
    attempts = []

    original_release = service.client.finish_managed_turn

    async def release(*args):
        assert await original_release(*args)
        if fault == 'release_ack':
            raise TimeoutError('release response lost')
        return True

    async def interrupted(self, *args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1 and fault != 'release_ack':
            if fault == 'after_commit':
                await save(self, *args, **kwargs)
            raise TimeoutError('transient failure')
        return await save(self, *args, **kwargs)

    monkeypatch.setattr(WorkspaceCheckpoints, 'save', interrupted)
    release_probe = AsyncMock(side_effect=release)
    monkeypatch.setattr(service.client, 'finish_managed_turn', release_probe)
    async with service.assistant.turn(), service.assistant._opened(context):
        (directory,) = (pool / '0').iterdir()
        (directory / 'note').write_bytes(b'retry')
    _, head = await WorkspaceCheckpoints(service.ap).current(context)
    assert head['entries'][0]['sha256'] == hashlib.sha256(b'retry').hexdigest()
    assert 'pending_files' not in head
    assert len(attempts) == (2 if fault == 'before_commit' else 1)
    release_probe.assert_awaited_once()


@pytest.mark.skipif(os.getenv('LANGBOT_TEST_WORKSPACE_CHECKPOINT') != '1', reason='requires a local Docker test image')
async def test_offline_workspace_reopens_with_typed_io_and_rejects_old_writers(monkeypatch, tmp_path, artifact_store):
    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path / 'packets'))
    config = {
        'enabled': True,
        'backend': 'docker',
        'assistant_workspace_checkpoints': True,
        'local': {'image': 'python:3.12-alpine', 'workspace_quota_mb': 64, 'profile': 'offline'},
    }
    app = SimpleNamespace(instance_config=SimpleNamespace(data={'box': config}))
    context = request_context()
    await artifact_store(app, context)
    path = '/workspace/project.txt'
    action = BoxService.action_context(context)

    async def operate(query, op, path, **options):
        result = await service.execute_file_operation(parse_file_request(dict(op=op, path=path, **options)), query)
        assert result['ok'], result
        return result

    # Recreate the Runtime with the same private data directory and a new generation of compute.
    for restart in (False, True):
        async with endpoint(tmp_path / 'runtime', context) as client:
            app.box_service = service = BoxService(app, client=client)
            service._available = True
            async with service.assistant.turn():
                async with service.assistant._opened(context) as query:
                    bound = query.box.binding
                    if not restart:
                        await operate(query, 'write', path, content='stable bytes')
                        old = bound.handle
                    else:
                        assert bound.session_generation != old.generation
                        with pytest.raises(BoxSessionNotFoundError):
                            await client.upload_file(
                                old.session_id, path, b'stale write', action, expected_session_generation=old.generation
                            )
                    assert 'project.txt' in (await operate(query, 'list', '/workspace'))['entries']
                    assert (await operate(query, 'read', path))['content'] == 'stable bytes'
                    assert (await client.get_status(action))['capacity']['used'] == 1
            assert (await client.get_status(action))['capacity']['used'] == 0
            if restart:
                assert not (await service.assistant.reset(context))['exists']
            else:
                assert (await service.assistant.checkpoint(context))['new_blobs'] == 1
