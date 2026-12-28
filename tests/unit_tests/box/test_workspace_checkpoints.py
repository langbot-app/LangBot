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
