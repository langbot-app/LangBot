"""Exercise explicit checkpoints across two independent Box volumes and a tenant database."""

import asyncio
import contextlib
import logging
import os
from types import SimpleNamespace

import pytest
import websockets
from aiohttp.test_utils import TestServer
from langbot_plugin.box.backend import DockerBackend
from langbot_plugin.box.client import ActionRPCBoxClient
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.security import BOX_CONTROL_TOKEN_HEADER, BOX_INSTANCE_HEADER
from langbot_plugin.box.server import create_app
from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.runtime.io.connections.ws import WebSocketConnection
from langbot_plugin.runtime.io.handler import Handler

from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.box.checkpoints import WorkspaceCheckpoints
from tests.utils.artifact_store import _artifact_store  # noqa: F401


@contextlib.asynccontextmanager
async def endpoint(root, context, *, backend=None, config=None):
    logger = logging.getLogger(__name__)
    runtime = BoxRuntime(logger, data_dir=root / 'data', backends=[backend or DockerBackend(logger)])
    config = config or {'backend': 'docker', 'assistant_workspace_checkpoints': True}
    runtime.init(config)
    await runtime.initialize()
    token = 'workspace-checkpoint-test-control-token'
    server = TestServer(create_app(runtime, control_token=token, trusted_instance_uuid=context.instance_uuid))
    await server.start_server()
    try:
        url = str(server.make_url('/rpc/ws')).replace('http:', 'ws:', 1)
        async with websockets.connect(
            url,
            additional_headers={
                BOX_CONTROL_TOKEN_HEADER: token,
                BOX_INSTANCE_HEADER: context.instance_uuid,
            },
            proxy=None,
        ) as ws:
            handler = Handler(WebSocketConnection(ws), file_storage_dir=root / 'transfer')
            task = asyncio.create_task(handler.run())
            client = ActionRPCBoxClient(logger)
            client.set_handler(handler)
            try:
                await client.init(config)
                yield client
            finally:
                await handler.close()
                await asyncio.gather(task, return_exceptions=True)
    finally:
        await server.close()
        await runtime.shutdown()


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('LANGBOT_TEST_WORKSPACE_CHECKPOINT') != '1', reason='requires a local Docker test image')
async def test_durable_workspace_two_runtimes(tmp_path, artifact_store, monkeypatch):
    from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV

    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path / 'packets'))
    context = ExecutionContext(
        instance_uuid='checkpoint-test', workspace_uuid='00000000-0000-0000-0000-000000000001', placement_generation=1
    )
    action = ActionContext(
        instance_uuid=context.instance_uuid, workspace_uuid=context.workspace_uuid, placement_generation=1
    )
    ap = SimpleNamespace(instance_config=SimpleNamespace(data={}))
    await artifact_store(ap, context)
    store = WorkspaceCheckpoints(ap)
    spec = BoxSpec(
        session_id='assistant',
        durable_workspace='assistant',
        backend='docker',
        image='python:3.12-alpine',
        cmd='true',
        cpus=0.5,
        memory_mb=192,
        pids_limit=32,
        timeout_sec=60,
        workspace_quota_mb=96,
    )

    async with endpoint(tmp_path / 'a', context) as a, endpoint(tmp_path / 'b', context) as b:

        async def source(request, **params):
            return await a.workspace_checkpoint(request, action, **params)

        async def target(request, **params):
            return await b.workspace_checkpoint(request, action, **params)

        async def command(client, script):
            result = await client.execute(spec.model_copy(update={'cmd': script}), action)
            assert result.ok, (result.stderr, result.error if hasattr(result, 'error') else '')
            await client.delete_session('assistant', action_context=action)
            return result.stdout

        await command(
            a,
            'cd /workspace && python -m venv --copies env && mkdir empty && echo old > edit && touch obsolete && ln -s edit alias',
        )
        await command(
            a,
            'cd /workspace && python -c "from pathlib import Path; [Path(str(i)).write_bytes(bytes([i])*8388608) for i in range(8)]"',
        )
        original = await store.save(context, spec, source)
        await command(a, 'cd /workspace && rm obsolete && echo kept > edit')
        changed = await store.save(context, spec, source)
        assert original['pages'] > 1
        assert changed['new_blobs'] == 1
        assert changed['transfer_bytes'] < original['transfer_bytes']
        await command(a, 'ln -s /etc/passwd /workspace/invalid')
        with pytest.raises(Exception, match='[Ll]ink'):
            await store.save(context, spec, source)
        assert (await store.current(context))[1]['revision'] == changed['revision']
        await command(a, 'rm /workspace/invalid')

        # Lose the second page. The target must be unpublished and ownership
        # must still point to the last complete source checkpoint.
        async def interrupted(request, **params):
            if params.get('archive') is not None and not params['first']:
                raise OSError('interrupted transfer')
            return await target(request, **params)

        with pytest.raises(OSError, match='interrupted transfer'):
            await store.restore(context, spec, interrupted)
        assert (await store.current(context))[1]['revision'] == changed['revision']
        assert not (await b.get_durable_workspace('assistant', action))['exists']
        cold = await store.restore(context, spec, target)
        await asyncio.sleep(2.1)
        with monkeypatch.context() as checks:

            async def unexpected_get(*args, **kwargs):
                pytest.fail('An already identical workspace downloaded a stored blob')

            checks.setattr(store.store, 'get', unexpected_get)
            warm = await store.restore(context, spec, target)
        assert warm['pages'] == 1 and warm['transfer_bytes'] < cold['transfer_bytes']
        assert 'pip' in await command(
            b,
            'cd /workspace && test -d empty && test ! -e obsolete && test "$(cat alias)" = kept && env/bin/pip --version',
        )
        await command(a, 'echo stale > /workspace/edit')
        with pytest.raises(Exception, match='no longer the checkpoint writer'):
            await store.save(context, spec, source)
        await command(b, 'echo newer > /workspace/edit')
        latest = await store.save(context, spec, target)
        assert latest['revision'] != changed['revision']

        from datetime import UTC, datetime, timedelta
        from langbot.pkg.box.assistant import LAST_USED_KEY
        from langbot.pkg.persistence.workspace_metadata import get_workspace_metadata, upsert_workspace_metadata

        expired = datetime.now(UTC) - timedelta(days=31)
        async with ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await upsert_workspace_metadata(
                uow, context.workspace_uuid, LAST_USED_KEY, expired.isoformat(), target=ap.persistence_mgr
            )
        writer_a, _ = await source(spec, identity=True)
        before = await store.current(context)

        async def unexpected_delete():
            pytest.fail('Stale Runtime was allowed to clear the active checkpoint')

        assert not await store.clear(context, writer_a, unexpected_delete, idle_since=expired)
        assert await store.current(context) == before
        async with ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            assert await get_workspace_metadata(uow, context.workspace_uuid, LAST_USED_KEY) == expired.isoformat()

        with pytest.raises(Exception, match='already exists'):
            await store.restore(context, spec, source)
        assert (await store.current(context))[1]['revision'] == latest['revision']
        assert (await command(a, 'cat /workspace/edit')).strip() == 'stale'
        await a.delete_durable_workspace(spec, action)
        await b.delete_durable_workspace(spec, action)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('LANGBOT_TEST_WORKSPACE_CHECKPOINT') != '1', reason='requires a local Docker test image')
async def test_assistant_first_use_after_placement_handoff(tmp_path, artifact_store, monkeypatch):
    from dataclasses import replace

    import sqlalchemy as sa
    from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV
    from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
    from langbot.pkg.box.service import BoxService
    from langbot.pkg.entity.persistence.workspace import WorkspaceExecutionState

    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path / 'packets'))
    context = RequestContext(
        instance_uuid='assistant-checkpoint',
        placement_generation=1,
        auth_type='user-token',
        request_id='test',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='operator'),
        workspace=WorkspaceContext('00000000-0000-0000-0000-000000000001', 'member', 'owner', frozenset()),
    )
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'box': {
                    'enabled': True,
                    'backend': 'docker',
                    'assistant_workspace_checkpoints': True,
                    'local': {'image': 'python:3.12-alpine', 'workspace_quota_mb': 64, 'profile': 'offline'},
                }
            }
        )
    )
    await artifact_store(ap, context)
    async with endpoint(tmp_path / 'a', context) as a, endpoint(tmp_path / 'b', context) as b:
        service = BoxService(ap, client=a)
        ap.box_service = service
        service._available = True

        async def command(request, script):
            action = ActionContext(
                instance_uuid=request.instance_uuid,
                workspace_uuid=request.workspace_uuid,
                placement_generation=request.placement_generation,
            )
            async with service.assistant.turn():
                async with service.assistant._opened(request) as query:
                    result = await service.execute_tool({'command': script, 'timeout_sec': 10}, query)
                    assert result['ok'], result['stderr']
                assert (await service.client.get_status(action))['capacity']['used'] == 1
            assert (await service.client.get_status(action))['capacity']['used'] == 0
            return result['stdout']

        assert 'ready' in await command(context, 'echo ready > /workspace/note && cat /workspace/note')
        assert not (await service.assistant.describe(context))['awake']
        assert not await service.assistant.cleanup_idle(context)
        snapshot = (await WorkspaceCheckpoints(ap).current(context))[1]
        assert snapshot['entries'] and snapshot['activity']
        assert not await service.assistant.cleanup_idle(context)
        assert (await WorkspaceCheckpoints(ap).current(context))[1]['revision'] == snapshot['revision']
        service.client = b
        with pytest.raises(Exception, match='Explicit restore'):
            await command(context, 'cat /workspace/note')
        async with ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await uow.execute(
                sa.update(WorkspaceExecutionState)
                .where(WorkspaceExecutionState.workspace_uuid == context.workspace_uuid)
                .values(active_generation=2)
            )
        moved = replace(context, placement_generation=2)
        assert 'ready' in await command(moved, 'cat /workspace/note')

        # Another new Runtime observed the same eligible G1 checkpoint and paused.
        # Once the first G2 Runtime claims it, the second must not even send an install.
        async def unexpected_transfer(spec, **options):
            pytest.fail('stale automatic takeover touched the destination')

        with pytest.raises(Exception, match='selected for automatic handoff has changed'):
            await WorkspaceCheckpoints(ap).restore(
                ExecutionContext.from_request(moved),
                BoxSpec(session_id='assistant', cmd='true'),
                unexpected_transfer,
                expected_revision=snapshot['revision'],
            )
        assert not (await service.assistant.describe(moved))['awake']
        service.client = a
        with pytest.raises(Exception):
            await service.assistant.checkpoint(context)
        with pytest.raises(Exception, match='Explicit restore'):
            await command(moved, 'cat /workspace/note')
        service.client = b
        await service.assistant.reset(moved)
        assert (await WorkspaceCheckpoints(ap).current(moved))[1]['entries'] == []
        service.client = a
        with pytest.raises(Exception, match='Explicit restore'):
            await command(moved, 'cat /workspace/note')


@pytest.mark.asyncio
async def test_reset_fences_first_inflight_capture(tmp_path, artifact_store):
    from langbot_plugin.box import workspace_checkpoint as codec

    context = ExecutionContext(
        instance_uuid='checkpoint-reset', workspace_uuid='00000000-0000-0000-0000-000000000001', placement_generation=1
    )
    ap = await artifact_store(SimpleNamespace(instance_config=SimpleNamespace(data={})), context)
    store = WorkspaceCheckpoints(ap)
    folder = tmp_path / 'folder'
    folder.mkdir()
    (folder / 'before-reset').write_bytes(b'original')
    archive = codec.capture(folder, set(), 65536, 65536, 20)
    captured, release = asyncio.Event(), asyncio.Event()

    async def transfer(spec, **options):
        captured.set()
        await release.wait()
        return 'writer-a', archive

    async def remove_local():
        (folder / 'before-reset').unlink()

    pending = asyncio.create_task(store.save(context, BoxSpec(session_id='assistant', cmd='true'), transfer))
    await captured.wait()
    await store.clear(context, 'writer-b', remove_local)
    release.set()
    with pytest.raises(Exception, match='newer checkpoint'):
        await pending
    current = (await store.current(context))[1]
    assert current['writer'] == 'writer-b' and current['entries'] == []

    from datetime import UTC, datetime, timedelta
    from langbot.pkg.box.assistant import LAST_USED_KEY
    from langbot.pkg.persistence.workspace_metadata import get_workspace_metadata, upsert_workspace_metadata

    expired = datetime.now(UTC) - timedelta(days=31)
    refreshed = datetime.now(UTC).isoformat()
    async with ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
        await upsert_workspace_metadata(
            uow, context.workspace_uuid, LAST_USED_KEY, refreshed, target=ap.persistence_mgr
        )
    assert not await store.clear(context, 'writer-b', remove_local, idle_since=expired)
    async with ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
        assert await get_workspace_metadata(uow, context.workspace_uuid, LAST_USED_KEY) == refreshed
    assert (await store.current(context))[1]['revision'] == current['revision']


def test_checkpoint_limits_and_unsafe_tree_keep_source(tmp_path):
    from langbot_plugin.box import workspace_checkpoint as codec

    root = tmp_path / 'root'
    root.mkdir()
    (root / 'large').write_bytes(b'x' * 1024)
    with pytest.raises(ValueError, match='quota'):
        codec.capture(root, set(), 8192, 64, 8)
    with pytest.raises(ValueError, match='limit'):
        codec.capture(root, set(), 128, 8192, 8)
    (root / 'invalid').symlink_to('../outside')
    with pytest.raises(ValueError, match='link'):
        codec.capture(root, set(), 8192, 8192, 8)
    assert (root / 'large').stat().st_size == 1024


@pytest.mark.parametrize('mutation', ['none', 'sent', 'unsent', 'new_path'])
def test_capture_pages_scan_once_and_reject_a_changed_tree(tmp_path, monkeypatch, mutation):
    from langbot_plugin.box import workspace_checkpoint as codec

    root = tmp_path / 'data'
    root.mkdir()
    files = [root / str(n) for n in range(4)]
    for n, path in enumerate(files):
        path.write_bytes(bytes([n]) * 8192)

    scanned = 0
    original = codec._scan

    def scan(*args):
        nonlocal scanned
        scanned += 1
        return original(*args)

    monkeypatch.setattr(codec, '_scan', scan)
    limit, quota = 20000, 65536
    page, plan = codec.capture_page(root, set(), limit, quota, 24)
    entries, sent = codec.decode(page, limit, quota, 24)
    assert len(sent) == 2 and plan
    if mutation == 'sent':
        files[0].write_bytes(b'x' * 8192)
    if mutation == 'unsent':
        files[3].write_bytes(b'y' * 8192)
    if mutation == 'new_path':
        identity = codec._identity(root.lstat())
        original_identity = codec._identity
        monkeypatch.setattr(
            codec, '_identity', lambda st: identity if st.st_ino == identity[1] else original_identity(st)
        )
        (root / 'after-capture').touch()
    if mutation != 'none':
        with pytest.raises(ValueError, match='changed'):
            codec.capture_page(root, set(sent), limit, quota, 24, plan)
    else:
        last, completed = codec.capture_page(root, set(sent), limit, quota, 24, plan)
        same_entries, later = codec.decode(last, limit, quota, 24)
        assert completed is None and same_entries == entries
        assert set(later).isdisjoint(sent) and len(later) == 2
    assert scanned == 1


def test_matching_restore_reclaims_finished_stage_but_preserves_inflight_pages(tmp_path, monkeypatch):
    from langbot_plugin.box import workspace_checkpoint as codec

    source, target = tmp_path / 'source', tmp_path / 'target'
    source.mkdir()
    (source / 'note').write_bytes(b'first')
    limit = 65536
    packet = codec.capture(source, set(), limit, limit, 12)
    manifest, _ = codec.decode(packet, limit, limit, 12)

    def lost_after_install(*args):
        raise RuntimeError('simulated stop after rename')

    with monkeypatch.context() as fault:
        fault.setattr(codec, 'discard_stage', lost_after_install)
        with pytest.raises(RuntimeError, match='stop after rename'):
            codec.hydrate(target, packet, limit, limit, 12, 'first', True, True)
    stage = target.with_suffix('.checkpoint-staging')
    assert stage.is_dir() and (target / 'note').read_bytes() == b'first'
    codec.verify_tree(target, manifest, limit, limit, 12)
    assert not stage.exists()
    codec.hydrate(target, packet, limit, limit, 12, 'other', True, False)
    codec.verify_tree(target, manifest, limit, limit, 12)
    assert (stage / 'attempt').read_text() == 'other'


def test_writer_identity_publication_can_retry_after_interruption(tmp_path, monkeypatch):
    from langbot_plugin.box import workspace_checkpoint as codec

    from pathlib import Path

    stamp = tmp_path / 'writer'
    with monkeypatch.context() as fault:

        def interrupt(source, destination):
            assert len(Path(source).read_text()) == 32
            raise OSError('interrupted before publication')

        fault.setattr(codec.os, 'link', interrupt)
        with pytest.raises(OSError, match='interrupted before publication'):
            codec.read_writer(stamp)
    assert not stamp.exists()
    writer = codec.read_writer(stamp)
    assert len(writer) == 32 and codec.read_writer(stamp) == writer


def test_search_stops_at_first_unreported_match():
    from langbot.pkg.box.checkpoint_history import _search

    class Counted(str):
        calls = 0

        def find(self, *args):
            self.calls += 1
            return super().find(*args)

    lines = list(range(1, 101))
    assert _search('hit\r\n' * 100, 'hit') == {'lines': lines, 'truncated': False}
    source = Counted('hit\u2028' * 1000)
    assert _search(source, 'hit') == {'lines': lines, 'truncated': True}
    assert source.calls == 101


@pytest.mark.asyncio
async def test_reduced_checkout_limits_leave_current_project_available(tmp_path, artifact_store):
    from langbot_plugin.box import workspace_checkpoint as codec
    from langbot_plugin.box.errors import BoxValidationError
    from langbot.pkg.api.application.assistant_operations import SandboxVersions

    context = ExecutionContext(
        instance_uuid='quota-test', workspace_uuid='00000000-0000-0000-0000-000000000001', placement_generation=1
    )
    store = WorkspaceCheckpoints(await artifact_store(SimpleNamespace(), context))
    spec = BoxSpec(session_id='assistant', cmd='true', workspace_quota_mb=4)
    project = tmp_path / 'project'
    project.mkdir()
    document = project / 'note'
    document.write_bytes(b'x' * (2 * 1024**2))
    info = {'awake': False, 'exists': True, 'atomic_checkout': True, 'limit': 4 * 1024**2}

    async def transfer(request, **params):
        if params.get('identity'):
            return 'writer', info
        if params.get('verify'):
            entries, _ = codec.decode(params['archive'], info['limit'], 4 * 1024**2, 500)
            codec.verify_tree(project, entries, info['limit'], 4 * 1024**2, 500)
            return 'writer', None
        return 'writer', codec.capture(project, set(params['known']), info['limit'], 4 * 1024**2, 500)

    large = (await store.save(context, spec, transfer))['revision']
    fork = SandboxVersions(action='fork', expected_revision=large, version=large, branch='large')
    await store.history.run(context, spec, transfer, fork)
    document.write_bytes(b'small')
    current = (await store.save(context, spec, transfer))['revision']
    before = await store.current(context)
    with pytest.raises(BoxValidationError, match='quota'):
        rollback = SandboxVersions(action='rollback', expected_revision=current, version=large)
        await store.history.run(context, spec.model_copy(update={'workspace_quota_mb': 1}), transfer, rollback)
    assert await store.current(context) == before
    info['limit'] = 65536
    with pytest.raises(BoxValidationError, match='transfer limit'):
        switch = SandboxVersions(action='switch', expected_revision=current, branch='large')
        await store.history.run(context, spec, transfer, switch)
    assert await store.current(context) == before
    assert document.read_bytes() == b'small'
    # Older Runtimes cannot preflight direct writes or report a confirmed conflict.
    assert 'write' not in (await store.history.run(context, spec, transfer, SandboxVersions(action='list')))['actions']
    request = SandboxVersions(action='write', expected_revision=current, path='second', content_base64='YQ==')
    with pytest.raises(BoxValidationError, match='Upgrade the Box Runtime'):
        await store.history.run(context, spec, transfer, request)
    info['max_entries'] = 1
    with pytest.raises(BoxValidationError, match='entry limit'):
        await store.history.run(context, spec, transfer, request)
    assert await store.current(context) == before
    assert not (project / 'second').exists()
    assert (await store.save(context, spec, transfer))['revision'] != current


@pytest.mark.asyncio
async def test_history_pins_prune_and_failed_commit(tmp_path, artifact_store, monkeypatch):
    import base64
    from langbot_plugin.box import workspace_checkpoint as codec
    from langbot_plugin.box.errors import BoxValidationError
    from langbot.pkg.api.application.assistant_operations import SandboxVersions

    context = ExecutionContext(
        instance_uuid='version-test', workspace_uuid='00000000-0000-0000-0000-000000000001', placement_generation=1
    )
    ap = await artifact_store(SimpleNamespace(), context)
    store = WorkspaceCheckpoints(ap)
    spec = BoxSpec(session_id='assistant', cmd='true', workspace_quota_mb=64)
    project = tmp_path / 'project'
    project.mkdir()
    for n in range(260):
        (project / f'asset-{n}').write_bytes(b'unchanged')
    document = project / 'note'
    document.write_bytes(b'original')

    async def transfer(request, **params):
        if params.get('identity'):
            return 'writer', {'awake': False, 'exists': True, 'limit': 2**20}
        if params.get('abort'):
            return 'writer', None
        return 'writer', codec.capture(project, set(params['known']), 2**20, 2**20, 500)

    async def version(action, **params):
        return await store.history.run(context, spec, transfer, SandboxVersions(action=action, **params))

    first = await store.save(context, spec, transfer)
    original = first['revision']
    old_blobs = (await store.current(context))[1]['blobs']
    assert 'history' not in (await store.current(context))[1]
    fork = await version('fork', expected_revision=original, version=original, branch='review')
    with pytest.raises(BoxValidationError, match='Refresh'):
        await version('retain', expected_revision=original, keep=2)
    with pytest.raises(BoxValidationError, match='atomic Runtime'):
        await version('switch', expected_revision=fork['revision'], branch='review')
    managed = spec.model_copy(update={'managed_assistant': True, 'backend': 'opensandbox'})
    assert not (await store.history.run(context, managed, transfer, SandboxVersions(action='list')))['atomic_checkout']
    with monkeypatch.context() as older_sdk:
        older_sdk.delattr(codec, 'manifest_digest')
        assert not store.supports_checkout({'atomic_checkout': True})
    with pytest.raises(BoxValidationError, match='Managed OpenSandbox'):
        await store.history.run(
            context,
            managed,
            transfer,
            SandboxVersions(action='load', expected_revision=fork['revision'], roots=['note']),
        )
    document.write_bytes(b'new contents')

    with monkeypatch.context() as fault:

        async def fail_after_publish(*args):
            raise RuntimeError('commit failed')

        fault.setattr(store.history, 'collect', fail_after_publish)
        with pytest.raises(RuntimeError, match='commit failed'):
            await store.save(context, spec, transfer)
    assert (await version('list'))['revision'] == fork['revision']
    second = await store.save(context, spec, transfer)
    assert second['new_blobs'] == 1
    latest = second['revision']
    assert (await version('list'))['branches'] == {'main': latest, 'review': original}
    reads = []
    get = store.store.get

    async def counted(context, ref, **options):
        reads.append(ref)
        return await get(context, ref, **options)

    monkeypatch.setattr(store.store, 'get', counted)
    assert (await version('files', version=original))['next_offset'] == 100
    assert len((await version('files', version=latest, offset=200))['entries']) == 61
    assert not reads
    assert base64.b64decode((await version('read', version=original, path='note'))['content_base64']) == b'original'
    assert len(reads) == 1
    with pytest.raises(ValueError, match='relative project file path'):
        await version('read', version=latest, path='../note')
    with pytest.raises(BoxValidationError, match='regular file'):
        await version('read', version=latest, path='absent')
    assert len(reads) == 1
    dropped = await version('drop', expected_revision=latest, branch='review')
    assert dropped['versions'] == [latest]
    with pytest.raises(FileNotFoundError):
        await get(context, reads[0])
    (shared,) = set(old_blobs.values()) - set(reads)
    assert await get(context, shared) == b'unchanged'
    with pytest.raises(BoxValidationError, match='Unknown checkpoint version'):
        await version('files', version=original)
    await version('retain', expected_revision=dropped['revision'], keep=2)
    document.write_bytes(b'third')
    await store.save(context, spec, transfer)
    assert len((await version('list'))['versions']) == 2
    assert await store.clear(context, 'writer', lambda: asyncio.sleep(0))
    with pytest.raises(FileNotFoundError):
        await get(context, shared)
    with pytest.raises(BoxValidationError, match='Save a checkpoint'):
        await version('list')


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('LANGBOT_TEST_WORKSPACE_CHECKPOINT') != '1', reason='requires a local Docker test image')
async def test_administrator_file_checkout_and_lost_receipt(tmp_path, artifact_store, monkeypatch):
    import base64
    from dataclasses import replace
    from unittest.mock import AsyncMock
    import quart
    from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV
    from langbot.pkg.api.application import ApplicationAPI, ApplicationAPIException
    from langbot.pkg.api.application.assistant_operations import operations
    from langbot.pkg.api.authz import permissions_for_role
    from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
    from langbot.pkg.api.http.controller.groups.assistant import AssistantRouterGroup
    from langbot.pkg.box.service import BoxService

    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path / 'packets'))
    context = RequestContext(
        instance_uuid='versioned-assistant',
        placement_generation=1,
        auth_type='user-token',
        request_id='test',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='operator'),
        workspace=WorkspaceContext(
            '00000000-0000-0000-0000-000000000001', 'member', 'owner', permissions_for_role('owner')
        ),
    )
    ap = await artifact_store(SimpleNamespace(), context)
    ap.instance_config.data['box'] = {
        'enabled': True,
        'backend': 'docker',
        'assistant_workspace_checkpoints': True,
        'local': {'image': 'python:3.12-alpine', 'workspace_quota_mb': 64, 'profile': 'offline'},
    }
    ap.application_api = api = ApplicationAPI(ap, operations=operations())

    async def versions(action, **params):
        return await api.execute('assistant.sandbox.versions', context, {'action': action, **params})

    async def checkpoint():
        return (await api.execute('assistant.sandbox.checkpoint', context, {}))['revision']

    async with endpoint(tmp_path / 'a', context) as client, endpoint(tmp_path / 'b', context) as peer:
        ap.box_service = service = BoxService(ap, client=client)
        service._available = True

        async def command(script):
            async with service.assistant.turn():
                async with service.assistant._opened(context) as query:
                    result = await service.execute_tool({'command': script, 'timeout_sec': 10}, query)
                    assert result['ok'], result
                    return result['stdout'].strip()

        viewer = replace(
            context, workspace=replace(context.workspace, role='viewer', permissions=permissions_for_role('viewer'))
        )
        with pytest.raises(ApplicationAPIException) as denied:
            await api.execute('assistant.sandbox.versions', viewer, {'action': 'list'})
        assert denied.value.error.status_code == 403
        with pytest.raises(ApplicationAPIException):
            await versions('rollback', version='a' * 32)
        await command('cd /workspace && echo original > note && dd if=/dev/zero of=shared bs=1M count=3')
        original = await checkpoint()
        app = quart.Quart(__name__)
        router = AssistantRouterGroup(ap, app)
        router._authenticate_account = AsyncMock(
            return_value=(SimpleNamespace(uuid='operator'), 'test@example.invalid')
        )
        router._resolve_account_context = AsyncMock(return_value=viewer)
        await router.initialize()
        web = app.test_client()
        url = '/api/v1/assistant/sandbox/versions'
        headers = {'Authorization': 'Bearer synthetic'}
        read = {'action': 'read', 'version': original, 'path': 'note'}
        assert (await web.post(url, headers={'X-API-Key': 'synthetic'}, json=read)).status_code == 401
        assert (await web.post(url, headers=headers, json=read)).status_code == 403
        router._resolve_account_context.return_value = context
        response = await web.post(url, headers=headers, json=read)
        assert base64.b64decode((await response.get_json())['data']['content_base64']) == b'original\n'
        retain = {'action': 'retain', 'expected_revision': original, 'keep': 4}
        assert (await web.post(url, headers=headers, json=retain)).status_code == 200
        assert (await versions('list'))['atomic_checkout']
        await command('echo main > /workspace/note')
        main = await checkpoint()
        fork = await versions('fork', branch='experiment', expected_revision=main, version=original)
        installed = []
        rpc = client.workspace_checkpoint

        async def lose_confirmation(*args, **params):
            receipt = await rpc(*args, **params)
            if params.get('replace_digest') and params['last']:
                installed.append(True)
                raise TimeoutError('lost the swap response')
            return receipt

        async def forbid_replay(*args, **kwargs):
            pytest.fail('File checkout attempted to replay a command or tool')

        async def switch():
            return await versions('switch', branch='experiment', expected_revision=fork['revision'])

        with monkeypatch.context() as lost:
            lost.setattr(client, 'workspace_checkpoint', lose_confirmation)
            lost.setattr(service, 'execute_tool', forbid_replay)
            with pytest.raises(ApplicationAPIException):
                await switch()
        assert installed == [True]
        assert (await versions('list'))['checkout'] == {'branch': 'experiment', 'version': original}
        with pytest.raises(Exception, match='pending file checkout'):
            await command('false')
        with pytest.raises(ApplicationAPIException):
            await checkpoint()
        with pytest.raises(ApplicationAPIException):
            await versions('cancel', expected_revision=fork['revision'])
        switched = await switch()
        assert switched['transfer_bytes'] < 3 * 1024 * 1024
        assert await command('cat /workspace/note') == 'original'
        # A lost direct write can only be reconciled with the same path and content.
        write = {'expected_revision': switched['revision'], 'path': 'note'}
        data = base64.b64encode(b'changed').decode()
        with monkeypatch.context() as lost:
            lost.setattr(client, 'workspace_checkpoint', lose_confirmation)
            lost.setattr(service, 'execute_tool', forbid_replay)
            with pytest.raises(ApplicationAPIException):
                await versions('write', **write, content_base64=data)
        assert installed == [True, True]
        pending = await versions('list')
        assert pending['checkout']['write'] == 'note' and pending['branches']['experiment'] == original
        with pytest.raises(ApplicationAPIException):
            await versions('write', **write, content_base64='YQ==')
        written = await versions('write', **write, content_base64=data)
        item = await versions('read', version=written['branches']['experiment'], path='note')
        assert base64.b64decode(item['content_base64']) == b'changed'
        assert await command('cat /workspace/note') == 'changed'
        await command('echo branch > /workspace/note')
        with pytest.raises(ApplicationAPIException):
            await versions('switch', branch='main', expected_revision=written['revision'])
        assert not (await versions('list'))['checkout']
        branch = await checkpoint()
        restored = await versions('switch', branch='main', expected_revision=branch)
        assert await command('cat /workspace/note') == 'main'
        assert restored['branches'] == {'main': main, 'experiment': branch}
        with monkeypatch.context() as guard:
            guard.setattr(service, 'execute_tool', forbid_replay)
            guard.setattr(service, 'create_session', forbid_replay)
            guard.setattr(client, 'execute', forbid_replay)
            rollback = await versions('rollback', version=original, expected_revision=restored['revision'])
        assert rollback['branches'] == {'main': original, 'experiment': branch}
        service.client = peer
        available = (await versions('list'))['actions']
        assert 'load' in available and not {'write', 'edit', 'switch', 'rollback'} & set(available)
        # A fresh placement can start from one root without fetching the large shared object.
        loaded = await versions('load', expected_revision=rollback['revision'], roots=['note'])
        assert loaded['transfer_bytes'] < 3 * 1024 * 1024
        assert await command('test ! -e /workspace/shared && cat /workspace/note') == 'original'
        migrated = await versions('list')
        assert migrated['branches'] == rollback['branches']
        await command('echo edited > /workspace/note && echo conflict > /workspace/shared')
        with pytest.raises(ApplicationAPIException):
            await checkpoint()
        assert (await versions('list'))['revision'] == migrated['revision']
        await command('rm /workspace/shared')
        edited = await checkpoint()
        full = await versions('load', expected_revision=edited, roots=[])
        assert full['transfer_bytes'] > 3 * 1024 * 1024
        assert await command('test "$(wc -c < /workspace/shared)" -eq 3145728 && cat /workspace/note') == 'edited'
        await versions('switch', branch='experiment', expected_revision=full['revision'])
        assert await command('test -s /workspace/shared && cat /workspace/note') == 'branch'
        await service.assistant.reset(context)
