"""Storage work should scale with input batches, not repeated payload copies."""

from contextlib import contextmanager

import pytest
import sqlalchemy as sa

from tests.integration.storage.test_artifact_management import _pins, _system
from tests.integration.storage.test_artifact_run_outputs import _start_run
from tests.integration.storage.artifact_helpers import (
    _expire,
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@contextmanager
def _statements(case):
    statements = []

    def record(_conn, _cursor, sql, _params, _context, _many):
        statements.append(' '.join(sql.lower().split()))

    engine = case.a.engine.sync_engine
    sa.event.listen(engine, 'before_cursor_execute', record)
    try:
        yield statements
    finally:
        sa.event.remove(engine, 'before_cursor_execute', record)


async def test_input_batch_reuses_pins_and_releases_only_the_target_run(artifact_replicas):  # noqa: F811
    case = artifact_replicas
    service = case.a.app.artifact_service
    ids = [(await service.create(case.context, f'{n}.txt', b'upload'))['id'] for n in range(4)]
    first, second = await _start_run(case), await _start_run(case)
    await service.bind_run_inputs(case.context, first, ids[:1])
    await service.bind_run_inputs(case.context, second, ids)
    await service.retain(case.context, ids[0])
    with _statements(case) as bound:
        await service.bind_run_inputs(case.context, first, ids[::-1])
    for key in ids:
        assert sum(pin['holder_type'] == 'run_input' for pin in await _pins(case, key)) == 2
    with _statements(case) as released:
        await service.release_run_inputs(first)
    await service.release_run_inputs(first)
    for key in ids:
        pins = await _pins(case, key)
        assert [p['holder_id'] for p in pins if p['holder_type'] == 'run_input'] == [second.trigger_principal.run_id]
        assert (await case.b.app.artifact_service.read_bound_run_inputs(second, [key]))[key]['content'] == b'upload'
    assert any(pin['holder_type'] == 'principal' for pin in await _pins(case, ids[0]))
    with pytest.raises(FileNotFoundError):
        await service.read_bound_run_inputs(first, [ids[0]])
    assert sum(s.startswith('insert into artifact_references') for s in bound) == 1
    assert sum(s.startswith('delete from artifact_references') for s in released) == 1


async def test_upload_insert_needs_no_retention_rewrite_and_gc_needs_no_blob(artifact_replicas):  # noqa: F811
    case = artifact_replicas
    service = case.a.app.artifact_service
    owner = 'account:' + case.context.principal.account_uuid
    with _statements(case) as created:
        result = await service.create_legacy_upload(
            case.context, owner_type='upload_document', owner=owner, key='cost.txt', value=b'x' * 262144
        )
    artifact = result['artifact']
    assert artifact['lifecycle'] == 'persistent' and artifact['expires_at'] is None
    with _statements(case) as read:
        assert (await service.read(case.context, artifact['id']))['content'] == b'x' * 262144
    assert [p['holder_type'] for p in await _pins(case, artifact['id'])] == ['legacy_alias']
    await service.consume_document_upload(case.context, result['file_key'], owner)
    await _expire(case.a, case.context, artifact['id'])
    with _statements(case) as collected:
        assert await service.collect_expired(_system(case)) == 1
    assert not any('content_objects.value' in s for s in collected)
    assert not any(s.startswith('update artifacts ') for s in created)
    assert sum(' from workspaces ' in s for s in created) == 1
    assert sum(s.startswith('select ') and ' from artifacts ' in s for s in read) == 1


async def test_batch_alias_removal_preserves_other_pins_and_retries(artifact_replicas):  # noqa: F811
    case = artifact_replicas
    service = case.a.app.artifact_service
    storage = service.content
    owner = 'account:' + case.context.principal.account_uuid
    uploads = [
        await service.create_legacy_upload(
            case.context, owner_type='upload_document', owner=owner, key=f'alias-{n}.txt', value=b'content'
        )
        for n in range(3)
    ]
    held, temporary, untouched = [item['artifact']['id'] for item in uploads]
    keys = [item['file_key'] for item in uploads]
    run = await _start_run(case)
    await service.bind_run_inputs(case.context, run, [temporary])
    await service.retain(case.context, held)
    with pytest.raises(ValueError):
        await storage.delete_aliases(case.context, [*keys, *(str(n) for n in range(18))])
    assert all([await storage.alias_ref(case.context, key) for key in keys])

    with _statements(case) as removed:
        await storage.delete_aliases(case.context, [keys[1], keys[0], keys[1]])
    assert sum(s.startswith('delete from content_aliases') for s in removed) == 1
    assert sum(s.startswith('delete from artifact_references') for s in removed) == 1
    assert await storage.alias_ref(case.context, keys[0]) is None
    assert await storage.alias_ref(case.context, keys[1]) is None
    assert await storage.alias_ref(case.context, keys[2])
    assert [p['holder_type'] for p in await _pins(case, held)] == ['principal']
    assert [p['holder_type'] for p in await _pins(case, temporary)] == ['run_input']
    assert [p['holder_type'] for p in await _pins(case, untouched)] == ['legacy_alias']
    assert (await service.get(case.context, held))['expires_at'] is None
    expires = (await service.get(case.context, temporary))['expires_at']
    assert expires
    await storage.delete_aliases(case.context, keys[:2])
    assert (await service.get(case.context, temporary))['expires_at'] == expires
    await _expire(case.a, case.context, temporary)
    assert await service.collect_expired(_system(case)) == 0
    assert (await case.b.app.artifact_service.read_bound_run_inputs(run, [temporary]))[temporary][
        'content'
    ] == b'content'
    await service.release_run_inputs(run)
    assert await service.collect_expired(_system(case)) == 1
    assert (await service.read(case.context, held))['content'] == b'content'


async def test_gc_rechecks_a_lease_committed_after_discovery(artifact_replicas, monkeypatch):  # noqa: F811
    """A stale GC candidate cannot override a lease committed by a second Core."""
    import datetime as dt
    from langbot.pkg.entity.persistence.artifact import ArtifactReference

    case = artifact_replicas
    service = case.a.app.artifact_service
    asset = await service.create(case.context, 'late-lease.txt', b'protected')
    await _expire(case.a, case.context, asset['id'])
    collect = service._collect_batch

    async def before_lock(context, ids):
        assert ids == [asset['id']]
        artifact_id = ids[0]
        async with case.b.app.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await uow.execute(
                sa.insert(ArtifactReference).values(
                    workspace_uuid=context.workspace_uuid,
                    artifact_id=artifact_id,
                    holder_type='read_lease',
                    holder_id='late-reader',
                    expires_at=dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(minutes=1),
                )
            )
        return await collect(context, ids)

    with monkeypatch.context() as patch:
        patch.setattr(service, '_collect_batch', before_lock)
        assert await service.collect_expired(_system(case)) == 0
    assert [pin['holder_id'] for pin in await _pins(case, asset['id'])] == ['late-reader']
    async with case.b.app.persistence_mgr.tenant_uow(case.context.workspace_uuid) as uow:
        await uow.execute(
            sa.update(ArtifactReference)
            .where(
                ArtifactReference.workspace_uuid == case.context.workspace_uuid,
                ArtifactReference.artifact_id == asset['id'],
                ArtifactReference.holder_id == 'late-reader',
            )
            .values(expires_at=dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(seconds=1))
        )
    assert await service.collect_expired(_system(case)) == 1
    assert await service.collect_expired(_system(case)) == 0


@pytest.mark.parametrize('legacy', [False, True])
async def test_upload_checks_placement_in_the_write_transaction(artifact_replicas, monkeypatch, legacy):  # noqa: F811
    from langbot.pkg.api.authz import WorkspaceRequiredError
    from langbot.pkg.entity.persistence.workspace import WorkspaceExecutionState
    from tests.integration.storage.test_dashboard_artifact_inputs import _upload

    case = artifact_replicas
    service = case.a.app.artifact_service
    engine = case.a.engine.sync_engine
    commits = []

    def upload(name):
        return _upload(case, name) if legacy else service.create(case.context, name, b'content')

    def commit(_connection):
        commits.append(True)

    sa.event.listen(engine, 'commit', commit)
    try:
        with _statements(case) as sql:
            await upload('first.txt')
    finally:
        sa.event.remove(engine, 'commit', commit)
    assert len(commits) == 1
    assert sum(' from workspaces ' in stmt for stmt in sql) == 1

    put = service.content.put

    async def fence_before_write(context, **kwargs):
        async with case.b.app.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await uow.execute(
                sa.update(WorkspaceExecutionState)
                .where(WorkspaceExecutionState.workspace_uuid == context.workspace_uuid)
                .values(write_fenced=True)
            )
        return await put(context, **kwargs)

    monkeypatch.setattr(service.content, 'put', fence_before_write)
    with _statements(case) as sql, pytest.raises(WorkspaceRequiredError):
        await upload('blocked.txt')
    assert not any(stmt.startswith('insert into ') for stmt in sql)


async def test_gc_batches_metadata_honors_limit_and_skips_live_pins(artifact_replicas):  # noqa: F811
    case = artifact_replicas
    service = case.a.app.artifact_service
    ids = sorted([(await service.create(case.context, f'{n}.txt', b'x'))['id'] for n in range(6)])
    await service.retain(case.context, ids[0])
    for key in ids:
        await _expire(case.a, case.context, key)
    with _statements(case) as sql:
        assert await service.collect_expired(_system(case), limit=4) == 4
    assert sum(stmt.startswith('delete from artifacts ') for stmt in sql) == 1
    assert sum(stmt.startswith('delete from artifact_references ') for stmt in sql) == 1
    assert not any('content_objects.value' in stmt for stmt in sql)
    assert [pin['holder_type'] for pin in await _pins(case, ids[0])] == ['principal']
    assert await case.b.app.artifact_service.collect_expired(_system(case)) == 1
    assert await service.collect_expired(_system(case)) == 0


async def test_gc_isolates_legacy_fk_and_checks_each_locator_after_commit(artifact_replicas, monkeypatch):  # noqa: F811
    from langbot.pkg.entity.persistence.content import ContentAlias, ContentObject
    from tests.integration.storage.artifact_helpers import _content_ref

    case = artifact_replicas
    app = case.a.app
    service = app.artifact_service
    workspace = case.context.workspace_uuid
    ids = sorted([(await service.create(case.context, f'{n}.txt', b'protected'))['id'] for n in range(4)])
    for key in ids:
        await _expire(case.a, case.context, key)
    ref = await _content_ref(case.a, case.context, ids[2])

    async def protect():
        async with case.b.app.persistence_mgr.tenant_uow(workspace) as uow:
            await uow.execute(sa.insert(ContentAlias).values(workspace_uuid=workspace, key='late', content_ref=ref))

    if case.minio:
        # Simulate a second Core retaining a later locator while the first DELETE waits.
        provider, _ = await service.content._s3('archive')
        delete = provider.delete
        calls = []
        remaining = []

        async def pause_first(key):
            assert app.persistence_mgr.current_session() is None
            calls.append(key)
            if len(calls) == 1:
                await protect()
            # A concurrent collector may see an in-flight DELETE, never the completed prefix.
            async with case.b.app.persistence_mgr.tenant_uow(workspace) as uow:
                stored = sa.select(ContentObject.ref).where(
                    ContentObject.workspace_uuid == workspace, ContentObject.owner.in_(ids)
                )
                remaining.append(len((await uow.execute(stored)).all()))
            await delete(key)

        monkeypatch.setattr(provider, 'delete', pause_first)
    else:
        # A legacy alias can reject the byte DELETE even without an ArtifactReference.
        await protect()

    assert await service.collect_expired(_system(case)) == 3
    if case.minio:
        assert len(calls) == 3
        assert remaining == [4, 3, 2]
    assert await service.content.get(_system(case), ref) == b'protected'
    assert await service.collect_expired(_system(case)) == 0
    async with app.persistence_mgr.tenant_uow(workspace) as uow:
        await uow.execute(
            sa.delete(ContentAlias).where(ContentAlias.workspace_uuid == workspace, ContentAlias.key == 'late')
        )
    assert await case.b.app.artifact_service.collect_expired(_system(case)) == 1
    assert await service.collect_expired(_system(case)) == 0
