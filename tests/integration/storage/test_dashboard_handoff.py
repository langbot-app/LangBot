"""Real admission and run grants around reusable dashboard bytes."""
# ruff: noqa: F811

import asyncio
import copy
from dataclasses import replace
import gc
import weakref

import pytest

from langbot.pkg.agent.runner import dashboard_inputs as inputs, input_spool
from langbot.pkg.storage.artifacts import ArtifactError
from tests.integration.storage.test_artifact_management import _pins, _system
from tests.integration.storage.test_artifact_run_outputs import _start_run, _end_run
from tests.integration.storage.test_artifacts import (
    _expire,
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.integration.storage.test_dashboard_artifact_inputs import BODY, _admit, _part, _socket, _upload
from tests.integration.storage.test_input_artifact_actions import input_actions  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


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
    read = service._read_owned

    async def trace(*args, **kwargs):
        calls.append(kwargs.get('cached_content'))
        return await read(*args, **kwargs)

    monkeypatch.setattr(service, '_read_owned', trace)
    results = await asyncio.gather(*(inputs.read_dashboard_upload(service, link) for _ in range(3)))
    assert all(result['content'] == BODY for result in results)
    assert calls == [None, BODY, BODY]
    assert input_spool._memory_bytes == baseline + len(BODY)
    run = await _start_run(x.case, x.run_id)
    assert await inputs.bind_run_inputs(x.case.a.app, x.query, run)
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
        input_spool.release(x.query)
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
            assert (await inputs.read_dashboard_upload(service, grant))['content'] == BODY
        assert input_spool._memory_bytes == baseline + 2 * len(BODY)
        await _expire(case.a, case.context, link.artifact_id)
        with pytest.raises(ArtifactError, match='expired'):
            await inputs.read_dashboard_upload(service, link)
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
    assert (await inputs.read_dashboard_upload(service, link))['content'] == BODY
    assert input_spool._memory_bytes == baseline + len(BODY)
    async with asyncio.timeout(4):
        while input_spool._memory_bytes != baseline:
            await asyncio.sleep(0.02)
    monkeypatch.setattr(inputs, 'READ_LEASE_SECONDS', 120)
    assert (await inputs.read_dashboard_upload(service, link))['content'] == BODY
    ref = weakref.ref(link)
    del chain, link
    gc.collect()
    assert ref() is None
    assert input_spool._memory_bytes == baseline


async def test_cancelled_reader_leaves_an_independent_retry(artifact_replicas, monkeypatch):
    case = artifact_replicas
    service = case.a.app.artifact_service
    _, link = await _accepted(case)
    original = service.read_dashboard_upload
    used = []
    entered = asyncio.Event()

    async def cancel_first(upload, *, cached_content):
        used.append(cached_content)
        if len(used) == 1:
            entered.set()
            await asyncio.Event().wait()
        return await original(upload, cached_content=cached_content)

    monkeypatch.setattr(service, 'read_dashboard_upload', cancel_first)
    first = asyncio.create_task(inputs.read_dashboard_upload(service, link))
    await asyncio.wait_for(entered.wait(), 3)
    second = asyncio.create_task(inputs.read_dashboard_upload(service, link))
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
        await inputs.bind_run_inputs(case.a.app, input_actions.query, run)
        service = case.a.app.artifact_service
        with pytest.raises(ArtifactError, match='size limit'):
            await service.read_bound_run_input(run, link.artifact_id, max_bytes=1)
        await service.release_run_inputs(run)
        assert not await _pins(case, link.artifact_id)
        return
    service = case.a.app.artifact_service
    input_actions.query.message_chain, link = await _accepted(case)
    run = await _start_run(case, input_actions.run_id)
    await inputs.bind_run_inputs(case.a.app, input_actions.query, run)
    started, resume = asyncio.Event(), asyncio.Event()
    read = service.content._read

    async def slow(row, limit):
        assert case.a.app.persistence_mgr.current_session() is None
        started.set()
        await resume.wait()
        return await read(row, limit)

    monkeypatch.setattr(service.content, '_read', slow)
    task = asyncio.create_task(service.read_bound_run_input(run, link.artifact_id))
    try:
        await asyncio.wait_for(started.wait(), 5)
        other = case.b.app.artifact_service
        await other.release_run_inputs(run)
        await _expire(case.b, case.context, link.artifact_id)
        assert [p['holder_type'] for p in await _pins(case, link.artifact_id)] == ['read_lease']
        assert await other.collect_expired(_system(case)) == 0
        with pytest.raises(FileNotFoundError):
            await service.read_bound_run_input(run, link.artifact_id, cached_content=BODY)
    finally:
        resume.set()
        result = await task
    assert result['content'] == BODY
    assert not await _pins(case, link.artifact_id)
    assert await other.collect_expired(_system(case)) == 1


async def test_mixed_input_union_checks_sender_limit_and_retention_before_consuming(input_actions):
    x = input_actions
    case, q = x.case, x.query
    service = case.a.app.artifact_service
    q.message_chain, upload = await _accepted(case)
    actual = (await inputs.read_dashboard_upload(service, upload))['content']
    assert upload.pending.data is actual
    baseline = input_spool._memory_bytes
    run = await _start_run(case, x.run_id)
    extra = await service.create(case.context, 'extra.txt', b'aux', 'text/plain')
    await service.retain(case.context, extra['id'])
    q._input_artifact_ids = frozenset([extra['id'], upload.artifact_id])
    q._input_artifact_context = replace(
        case.context, principal=replace(case.context.principal, account_uuid='different')
    )
    try:
        with pytest.raises(PermissionError, match='same sender'):
            await inputs.bind_run_inputs(case.a.app, q, run)
        q._input_artifact_context = replace(case.context, request_id='another-request')
        q._input_artifact_ids = frozenset(f'art_{n:032x}' for n in range(20))
        with pytest.raises(ValueError, match='20 unique'):
            await inputs.bind_run_inputs(case.a.app, q, run)
        assert [r['holder_type'] for r in await _pins(case, upload.artifact_id)] == ['read_lease']
        assert [r['holder_type'] for r in await _pins(case, extra['id'])] == ['principal']
        assert upload.pending.data is actual
        q._input_artifact_ids = frozenset([extra['id'], upload.artifact_id])
        assert await inputs.bind_run_inputs(case.a.app, q, run)
        assert input_spool.spool_for(q)._uploads[upload.artifact_id] is actual
        assert upload.pending.data is None and upload.pending.timer is None
        assert input_spool._memory_bytes == baseline
        assert (await x.raw(x.arguments)).code == 0
        assert (await x.raw({**x.arguments, 'ref': extra['id']})).code == 0
        assert [r['holder_type'] for r in await _pins(case, upload.artifact_id)] == ['run_input']
    finally:
        input_spool.release(q)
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
    await inputs.read_dashboard_upload(service, upload)
    run = await _start_run(case, x.run_id)
    previous = input_spool.spool_for(x.query)
    bind = service.bind_run_inputs

    async def close_after_grant(*args, **kwargs):
        await bind(*args, **kwargs)
        input_spool.release(x.query)

    monkeypatch.setattr(service, 'bind_run_inputs', close_after_grant)
    try:
        assert await inputs.bind_run_inputs(case.a.app, x.query, run)
        assert previous._closed and not previous._uploads
        assert (await x.raw(x.arguments)).code != 0
        assert input_spool._memory_bytes == baseline
    finally:
        await service.release_run_inputs(run)
        await _end_run(case, run)
