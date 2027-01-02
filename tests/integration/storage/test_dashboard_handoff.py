"""Real admission and run grants around reusable dashboard bytes."""
# ruff: noqa: F811

import asyncio
import copy
from dataclasses import replace
import gc
import weakref

import pytest

from langbot.pkg.agent.runner.run_inputs import InputGrant
from langbot.pkg.agent.runner.run_context import run_context
from langbot.pkg.agent.runner import dashboard_inputs as inputs, input_spool
from langbot.pkg.storage.artifacts import ArtifactError
from tests.integration.storage.test_artifact_management import _pins, _system
from tests.integration.storage.test_artifact_run_outputs import _start_run, _end_run
from tests.integration.storage.artifact_helpers import (
    _expire,
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.integration.storage.test_dashboard_artifact_inputs import BODY, _admit, _part, _socket, _upload
from tests.integration.storage.test_input_artifact_actions import input_actions  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _read(service, link):
    [(window, results)] = [batch async for batch in inputs.read_dashboard_uploads(service, [link])]
    assert window == [link]
    return results[link.artifact_id]


async def _accepted(case):
    document = await _upload(case)
    chain = await _admit(case, _socket(case), [_part(document)])
    return chain, inputs.dashboard_upload(chain[1])


async def test_dispatch_snapshot_moves_to_run_without_caching_authority(input_actions, monkeypatch):
    x = input_actions
    service = x.case.a.app.artifact_service
    x.query.message_chain, link = await _accepted(x.case)
    assert copy.deepcopy(link) is link
    baseline = input_spool._memory_bytes
    calls = []
    read = service._read_inputs

    async def trace(*args, **kwargs):
        calls.append(args[3].get(link.artifact_id))
        return await read(*args, **kwargs)

    monkeypatch.setattr(service, '_read_inputs', trace)
    results = await asyncio.gather(*(_read(service, link) for _ in range(3)))
    assert all(result['content'] == BODY for result in results)
    assert calls == [None, BODY, BODY]
    assert input_spool._memory_bytes == baseline + len(BODY)
    run = await _start_run(x.case, x.run_id)
    assert await run_context(x.query).inputs.bind(x.case.a.app, x.query, run)
    try:
        assert link.pending.data is None and link.pending.timer is None
        assert input_spool._memory_bytes == baseline + len(BODY)
        assert (await x.raw(x.arguments)).code == 0
        assert calls[-1] == BODY
        assert [pin['holder_type'] for pin in await _pins(x.case, link.artifact_id)] == ['run_input']
        await service.release_run_inputs(run)
        with pytest.raises(FileNotFoundError):
            await x.raw(x.arguments)
    finally:
        run_context(x.query).inputs.close()
        await _end_run(x.case, run)
    assert input_spool._memory_bytes == baseline


async def test_expired_owner_and_distinct_admission_never_inherit_access(artifact_replicas):
    case = artifact_replicas
    service = case.a.app.artifact_service
    chain, link = await _accepted(case)
    baseline = input_spool._memory_bytes
    duplicate = replace(link, handoff='dashboard:another')
    try:
        for grant in (link, duplicate):
            assert (await _read(service, grant))['content'] == BODY
        assert input_spool._memory_bytes == baseline + 2 * len(BODY)
        await _expire(case.a, case.context, link.artifact_id)
        with pytest.raises(ArtifactError, match='expired'):
            await _read(service, link)
        # The still-active dispatch pin blocks collection, but never grants a read.
        assert await service.collect_expired(_system(case)) == 0
    finally:
        for grant in (link, duplicate):
            grant.pending.clear()
    assert input_spool._memory_bytes == baseline
    assert chain[1].base64 == ''


async def test_abandoned_dispatch_expires_without_a_runner(artifact_replicas, monkeypatch):
    case = artifact_replicas
    service = case.a.app.artifact_service
    chain, link = await _accepted(case)
    baseline = input_spool._memory_bytes
    # Only shorten the memory deadline. Do not change DB retention.
    monkeypatch.setattr(inputs, 'READ_LEASE_SECONDS', 0.5)
    assert (await _read(service, link))['content'] == BODY
    assert input_spool._memory_bytes == baseline + len(BODY)
    async with asyncio.timeout(4):
        while input_spool._memory_bytes != baseline:
            await asyncio.sleep(0.02)
    monkeypatch.setattr(inputs, 'READ_LEASE_SECONDS', 120)
    assert (await _read(service, link))['content'] == BODY
    ref = weakref.ref(link)
    del chain, link
    gc.collect()
    assert ref() is None
    assert input_spool._memory_bytes == baseline


async def test_cancelled_reader_leaves_an_independent_retry(artifact_replicas, monkeypatch):
    case = artifact_replicas
    service = case.a.app.artifact_service
    _, link = await _accepted(case)
    original = service.read_dashboard_uploads
    used = []
    entered = asyncio.Event()

    async def cancel_first(context, ids, *, cached):
        used.append(cached.get(link.artifact_id))
        if len(used) == 1:
            entered.set()
            await asyncio.Event().wait()
        return await original(context, ids, cached=cached)

    monkeypatch.setattr(service, 'read_dashboard_uploads', cancel_first)
    first = asyncio.create_task(_read(service, link))
    await asyncio.wait_for(entered.wait(), 3)
    second = asyncio.create_task(_read(service, link))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    try:
        assert (await asyncio.wait_for(second, 5))['content'] == BODY
        assert used == [None, None]
    finally:
        link.pending.clear()


async def test_external_io_survives_unbind_and_gc(input_actions, monkeypatch):
    case = input_actions.case
    if not case.minio:
        # DB snapshots need no storage lease. Cover over-limit projection here.
        input_actions.query.message_chain, link = await _accepted(case)
        run = await _start_run(case, input_actions.run_id)
        await run_context(input_actions.query).inputs.bind(case.a.app, input_actions.query, run)
        service = case.a.app.artifact_service
        with pytest.raises(ArtifactError, match='size limit'):
            await service.read_bound_run_inputs(run, [link.artifact_id], max_bytes=1)
        await service.release_run_inputs(run)
        assert not await _pins(case, link.artifact_id)
        return
    service = case.a.app.artifact_service
    input_actions.query.message_chain, link = await _accepted(case)
    run = await _start_run(case, input_actions.run_id)
    await run_context(input_actions.query).inputs.bind(case.a.app, input_actions.query, run)
    started, resume = asyncio.Event(), asyncio.Event()
    read = service.content._read

    async def slow(row, limit):
        assert case.a.app.persistence_mgr.current_session() is None
        started.set()
        await resume.wait()
        return await read(row, limit)

    monkeypatch.setattr(service.content, '_read', slow)
    task = asyncio.create_task(service.read_bound_run_inputs(run, [link.artifact_id]))
    try:
        await asyncio.wait_for(started.wait(), 5)
        other = case.b.app.artifact_service
        await other.release_run_inputs(run)
        await _expire(case.b, case.context, link.artifact_id)
        assert [p['holder_type'] for p in await _pins(case, link.artifact_id)] == ['read_lease']
        assert await other.collect_expired(_system(case)) == 0
        with pytest.raises(FileNotFoundError):
            await service.read_bound_run_inputs(run, [link.artifact_id], cached={link.artifact_id: BODY})
    finally:
        resume.set()
        result = await task
    assert result[link.artifact_id]['content'] == BODY
    assert not await _pins(case, link.artifact_id)
    assert await other.collect_expired(_system(case)) == 1


async def test_mixed_input_union_checks_sender_limit_and_retention_before_consuming(input_actions):
    x = input_actions
    case, q = x.case, x.query
    service = case.a.app.artifact_service
    q.message_chain, upload = await _accepted(case)
    actual = (await _read(service, upload))['content']
    assert upload.pending.data is actual
    baseline = input_spool._memory_bytes
    run = await _start_run(case, x.run_id)
    extra = await service.create(case.context, 'extra.txt', b'aux', 'text/plain')
    await service.retain(case.context, extra['id'])
    inputs = run_context(q).inputs
    ids = frozenset([extra['id'], upload.artifact_id])
    inputs.grant = InputGrant(
        replace(case.context, principal=replace(case.context.principal, account_uuid='different')), ids
    )
    try:
        with pytest.raises(PermissionError, match='same sender'):
            await run_context(q).inputs.bind(case.a.app, q, run)
        inputs.grant = InputGrant(
            replace(case.context, request_id='another-request'), frozenset(f'art_{n:032x}' for n in range(20))
        )
        with pytest.raises(ValueError, match='20 unique'):
            await run_context(q).inputs.bind(case.a.app, q, run)
        assert [r['holder_type'] for r in await _pins(case, upload.artifact_id)] == ['read_lease']
        assert [r['holder_type'] for r in await _pins(case, extra['id'])] == ['principal']
        assert upload.pending.data is actual
        inputs.grant = replace(inputs.grant, ids=ids)
        assert await run_context(q).inputs.bind(case.a.app, q, run)
        assert run_context(q).inputs.get_spool()._uploads[upload.artifact_id] is actual
        assert upload.pending.data is None and upload.pending.timer is None
        assert input_spool._memory_bytes == baseline
        assert (await x.raw(x.arguments)).code == 0
        assert (await x.raw({**x.arguments, 'ref': extra['id']})).code == 0
        assert [r['holder_type'] for r in await _pins(case, upload.artifact_id)] == ['run_input']
    finally:
        run_context(q).inputs.close()
        upload.pending.clear()
        await service.release_run_inputs(run)
        await _end_run(case, run)
    assert input_spool._memory_bytes == baseline - len(BODY)
    assert not await _pins(case, upload.artifact_id)
    assert [r['holder_type'] for r in await _pins(case, extra['id'])] == ['principal']


async def test_late_handoff_cannot_repopulate_closed_spool(input_actions, monkeypatch):
    x = input_actions
    case = x.case
    service = case.a.app.artifact_service
    x.query.message_chain, upload = await _accepted(case)
    baseline = input_spool._memory_bytes
    await _read(service, upload)
    run = await _start_run(case, x.run_id)
    previous = run_context(x.query).inputs.get_spool()
    bind = service.bind_run_inputs

    async def close_after_grant(*args, **kwargs):
        await bind(*args, **kwargs)
        run_context(x.query).inputs.close()

    monkeypatch.setattr(service, 'bind_run_inputs', close_after_grant)
    try:
        assert await run_context(x.query).inputs.bind(case.a.app, x.query, run)
        assert previous._closed and not previous._uploads
        assert (await x.raw(x.arguments)).code != 0
        assert input_spool._memory_bytes == baseline
    finally:
        await service.release_run_inputs(run)
        await _end_run(case, run)


async def test_cached_dispatch_checks_fresh_scope_and_asset_together(input_actions, monkeypatch):
    from unittest.mock import Mock

    import sqlalchemy as sa
    from langbot.pkg.api.authz import PermissionDeniedError, WorkspaceRequiredError
    from langbot.pkg.entity.persistence.workspace import WorkspaceExecutionState
    from tests.integration.storage.test_artifact_input_costs import _statements

    x = input_actions
    case = x.case
    app = case.a.app
    service = app.artifact_service
    x.query.message_chain, link = await _accepted(case)
    run = await _start_run(case, x.run_id)
    asset = link.artifact_id
    await _read(service, link)
    assert link.pending.data == BODY

    def check_read(sql):
        reads = [s for s in sql if s.startswith('select ') and 'set_config(' not in s]
        assert len(reads) == 1
        assert 'workspaces' in reads[0] and 'artifacts' in reads[0]
        assert 'content_objects' not in reads[0]

    async def fence(enabled):
        async with case.b.app.persistence_mgr.tenant_uow(case.context.workspace_uuid) as uow:
            await uow.execute(
                sa.update(WorkspaceExecutionState)
                .where(WorkspaceExecutionState.workspace_uuid == case.context.workspace_uuid)
                .values(write_fenced=enabled)
            )

    try:
        with _statements(case) as hot:
            assert (await _read(service, link))['content'] == BODY
        check_read(hot)
        other = replace(link.context, principal=replace(link.context.principal, account_uuid='someone-else'))
        with pytest.raises(FileNotFoundError):
            await service.read_dashboard_uploads(other, [link.artifact_id], cached={link.artifact_id: BODY})
        denied = replace(link.context, workspace=replace(link.context.workspace, permissions=frozenset()))
        with pytest.raises(PermissionDeniedError):
            await service.read_dashboard_uploads(denied, [link.artifact_id], cached={link.artifact_id: BODY})
        stale = replace(link.context, placement_generation=link.context.placement_generation + 1)
        with pytest.raises(WorkspaceRequiredError):
            await service.read_dashboard_uploads(stale, [link.artifact_id], cached={link.artifact_id: BODY})
        await fence(True)
        with pytest.raises(WorkspaceRequiredError):
            await _read(service, link)
        await fence(False)
        with monkeypatch.context() as patch:
            guard = Mock()
            guard.require_active.side_effect = [None, RuntimeError('manifest expired')]
            patch.setattr(app, 'deployment_admission', guard, raising=False)
            with pytest.raises(WorkspaceRequiredError):
                await _read(service, link)
            assert guard.require_active.call_count == 2
        assert await run_context(x.query).inputs.bind(app, x.query, run)
        with _statements(case) as bound:
            assert (await service.read_bound_run_inputs(run, [asset], cached={asset: BODY}))[asset]['content'] == BODY
        check_read(bound)
        await fence(True)
        with pytest.raises(WorkspaceRequiredError):
            await service.read_bound_run_inputs(run, [asset], cached={asset: BODY})
        await fence(False)
        await service.release_run_inputs(run)
        with pytest.raises(FileNotFoundError):
            await service.read_bound_run_inputs(run, [asset], cached={asset: BODY})
    finally:
        await fence(False)
        link.pending.clear()
        run_context(x.query).inputs.close()
        await _end_run(case, run)


async def test_bound_cache_checks_lease_when_the_statement_executes(input_actions, monkeypatch):
    import datetime as dt

    import sqlalchemy as sa
    from langbot.pkg.storage import artifacts

    x = input_actions
    case = x.case
    service = case.a.app.artifact_service
    x.query.message_chain, link = await _accepted(case)
    run = await _start_run(case, x.run_id)
    await run_context(x.query).inputs.bind(case.a.app, x.query, run)
    engine = case.a.engine.sync_engine
    now = artifacts._now()

    def checkout_finished(_conn, statement, *_args):
        nonlocal now
        if statement.is_select:
            now += dt.timedelta(days=1)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(artifacts, '_now', lambda: now)
            sa.event.listen(engine, 'before_execute', checkout_finished)
            try:
                with pytest.raises(FileNotFoundError):
                    await service.read_bound_run_inputs(run, [link.artifact_id], cached={link.artifact_id: BODY})
            finally:
                sa.event.remove(engine, 'before_execute', checkout_finished)
    finally:
        run_context(x.query).inputs.close()
        await service.release_run_inputs(run)
        await _end_run(case, run)


async def test_batched_delivery_rechecks_every_pin_and_charges_positions(input_actions, monkeypatch):
    import base64
    from langbot.pkg.agent.runner import input_media
    from tests.integration.storage.test_artifact_input_costs import _statements

    x = input_actions
    case, app = x.case, x.case.a.app
    service = app.artifact_service
    docs = [await _upload(case, name) for name in ('a.txt', 'b.txt')]
    x.query.message_chain = await _admit(case, _socket(case), [_part(docs[i]) for i in (0, 1, 0)])
    run = await _start_run(case, x.run_id)
    ids = [doc['artifact']['id'] for doc in docs]
    assert await run_context(x.query).inputs.bind(app, x.query, run)
    state = run_context(x.query).inputs
    grants = (await x.registry.get(x.run_id))['authorization']['available_apis']
    refs = ['att-2', 'att-3', 'att-1']
    args = dict(x.arguments, refs=refs)
    del args['ref']
    baseline = input_spool._memory_bytes
    try:
        assert (await x.raw(args)).code != 0
        grants['input_attachment_batches'] = True
        grants['input_attachments'] = False
        assert (await x.raw(args)).code != 0
        grants['input_attachments'] = True
        for invalid in (
            dict(args, refs=[refs[0], ids[0]]),
            dict(args, offset=0),
            dict(args, refs=refs[:1] * 2),
            dict(args, caller_plugin_identity='another/runner'),
        ):
            assert (await x.raw(invalid)).code != 0
        assert (await x.render(args)).code != 0
        assert state.read_bytes == 0 and input_spool._memory_bytes == baseline
        monkeypatch.setattr(input_media, 'MAX_RUN_READ_BYTES', len(BODY) * 3 - 1)
        with _statements(case) as rejected, pytest.raises(ArtifactError, match='size limit'):
            await x.raw(args)
        assert not any('content_objects.value' in sql for sql in rejected)
        assert state.read_bytes == 0 and input_spool._memory_bytes == baseline
        monkeypatch.setattr(input_media, 'MAX_RUN_READ_BYTES', len(BODY) * 9)
        for cold in (True, False):
            with _statements(case) as queries:
                items = (await x.raw(args)).data['items']
            assert [row['ref'] for row in items] == refs
            assert [base64.b64decode(row['content']) for row in items] == [BODY] * 3
            assert sum('content_objects.value' in sql for sql in queries) == int(cold and not case.minio)
            assert sum(' from artifacts ' in sql and ' from agent_run ' in sql for sql in queries) == 1
            assert input_spool._memory_bytes == baseline + 2 * len(BODY)
        assert state.read_bytes == 6 * len(BODY)
        await service.release_run_inputs(run)
        await service.bind_run_inputs(case.context, run, ids[:1])
        with pytest.raises(FileNotFoundError):
            await x.raw(args)
        assert state.read_bytes == 6 * len(BODY)
        assert (await x.raw(x.arguments)).code == 0
        await _end_run(case, run)
        with pytest.raises(FileNotFoundError):
            await x.raw(dict(args, refs=refs[1:]))
    finally:
        run_context(x.query).inputs.close()
        await service.release_run_inputs(run)
    assert input_spool._memory_bytes == baseline


async def test_overlapping_dispatches_keep_identity_order_and_reload_only_misses(artifact_replicas, monkeypatch):
    from tests.integration.storage.test_artifact_input_costs import _statements

    case = artifact_replicas
    service = case.a.app.artifact_service
    links = [(await _accepted(case))[1] for _ in range(3)]
    baseline = input_spool._memory_bytes
    reads = []
    original = service.content._read

    async def count(row, limit):
        reads.append(row['id'])
        return await original(row, limit)

    async def consume(items):
        return [list(results) async for _, results in inputs.read_dashboard_uploads(service, items)]

    monkeypatch.setattr(service.content, '_read', count)
    try:
        with _statements(case) as queries:
            async with asyncio.timeout(10):
                await asyncio.gather(consume(links[:2]), consume(links[1::-1]))
            await consume(links)
        assert input_spool._memory_bytes == baseline + 3 * len(BODY)
        if case.minio:
            assert sorted(reads) == sorted(link.artifact_id for link in links)
        else:
            assert sum('content_objects.value' in sql for sql in queries) == 2
        await _expire(case.b, case.context, links[1].artifact_id)
        with pytest.raises(ArtifactError, match='expired'):
            await consume(links)
        assert not any(link.pending.lock.locked() for link in links)
    finally:
        for link in links:
            link.pending.clear()
    assert input_spool._memory_bytes == baseline


async def test_batch_read_failure_never_publishes_a_prefix(artifact_replicas, monkeypatch):
    case = artifact_replicas
    service = case.a.app.artifact_service
    links = [(await _accepted(case))[1] for _ in range(2)]
    pins = [await _pins(case, link.artifact_id) for link in links]
    for wrong in (replace(links[1], digest='0' * 64), replace(links[1], size=links[1].size + 1)):
        window = [links[0], wrong]
        with pytest.raises(ValueError, match='changed'):
            await anext(inputs.read_dashboard_uploads(service, window))
        assert all(link.pending.data is None and link.pending.timer is None for link in window)
    if case.minio:
        original = service.content._read
        started = asyncio.Event()
        calls = []

        async def block_second(row, limit):
            calls.append(row['id'])
            if len(calls) == 2:
                started.set()
                await asyncio.Event().wait()
            return await original(row, limit)

        monkeypatch.setattr(service.content, '_read', block_second)
        task = asyncio.create_task(anext(inputs.read_dashboard_uploads(service, links)))
        await asyncio.wait_for(started.wait(), 5)
        for link in links:
            assert len(await _pins(case, link.artifact_id)) == 2
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    for link, before in zip(links, pins, strict=True):
        assert not link.pending.lock.locked() and link.pending.data is None
        assert await _pins(case, link.artifact_id) == before
