"""Storage work should scale with input batches, not repeated payload copies."""

from contextlib import contextmanager

import pytest
import sqlalchemy as sa

from tests.integration.storage.test_artifact_management import _pins, _system
from tests.integration.storage.test_artifact_run_outputs import _start_run
from tests.integration.storage.test_artifacts import (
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
        assert (await case.b.app.artifact_service.read_bound_run_input(second, key))['content'] == b'upload'
    assert any(pin['holder_type'] == 'principal' for pin in await _pins(case, ids[0]))
    with pytest.raises(FileNotFoundError):
        await service.read_bound_run_input(first, ids[0])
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
    assert (await case.b.app.artifact_service.read_bound_run_input(run, temporary))['content'] == b'content'
    await service.release_run_inputs(run)
    assert await service.collect_expired(_system(case)) == 1
    assert (await service.read(case.context, held))['content'] == b'content'
