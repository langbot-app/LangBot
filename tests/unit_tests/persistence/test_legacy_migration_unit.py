"""Characterization unit tests for legacy filesystem migration fencing and checkpoints."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.persistence import user, workspace  # noqa: F401
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.persistence import legacy_migration
from langbot.pkg.persistence.legacy_migration import (
    _LEASE_SECONDS,
    _MAX_STATE_BYTES,
    MigrationBusyError,
    MigrationLeaseLostError,
    WorkspaceMigration,
    require_import_runtime,
)
from langbot.pkg.persistence.mgr import PersistenceManager


def _valid_context(
    *,
    instance_uuid: str = 'inst-1',
    workspace_uuid: str = 'ws-1',
    placement_generation: int = 1,
) -> ExecutionContext:
    return ExecutionContext(
        instance_uuid=instance_uuid,
        workspace_uuid=workspace_uuid,
        placement_generation=placement_generation,
    )


async def _make_sqlite_app(context: ExecutionContext):
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    binding = SimpleNamespace(
        instance_uuid=context.instance_uuid,
        workspace_uuid=context.workspace_uuid,
        placement_generation=context.placement_generation,
    )
    workspace_service = SimpleNamespace(get_execution_binding=AsyncMock(return_value=binding))
    ap = SimpleNamespace(
        workspace_service=workspace_service,
        logger=logging.getLogger('test-legacy-migration-unit'),
        persistence_mgr=None,
    )
    persistence_mgr = PersistenceManager(ap)
    persistence_mgr.db = SimpleNamespace(engine=engine, get_engine=lambda: engine)
    ap.persistence_mgr = persistence_mgr
    return ap, engine


def _valid_state(
    context: ExecutionContext,
    *,
    status: str = 'pending',
    owner: str | None = None,
    lease_until: int | float = 0,
    progress: dict | None = None,
    schema: object = 1,
    instance_uuid: str | None = None,
) -> dict:
    return {
        'schema': schema,
        'instance_uuid': context.instance_uuid if instance_uuid is None else instance_uuid,
        'status': status,
        'owner': owner,
        'lease_until': lease_until,
        'progress': {} if progress is None else progress,
    }


def test_require_import_runtime_enforces_network_box_handshake() -> None:
    require_import_runtime(SimpleNamespace())
    require_import_runtime(SimpleNamespace(box_service=None))
    require_import_runtime(SimpleNamespace(box_service=SimpleNamespace(enabled=False, available=False)))
    require_import_runtime(SimpleNamespace(box_service=SimpleNamespace(enabled=True, available=True)))

    blocked = SimpleNamespace(box_service=SimpleNamespace(enabled=True, available=False))
    with pytest.raises(RuntimeError, match='Complete the network Box handshake before importing legacy content'):
        require_import_runtime(blocked)


@pytest.mark.parametrize(
    'bad_context',
    [
        None,
        'ws-1',
        {'instance_uuid': 'inst-1', 'workspace_uuid': 'ws-1', 'placement_generation': 1},
        SimpleNamespace(instance_uuid='inst-1', workspace_uuid='ws-1', placement_generation=1),
        RequestContext(
            instance_uuid='inst-1',
            placement_generation=1,
            request_id='req-1',
            auth_type='session',
            principal=PrincipalContext(principal_type=PrincipalType.SYSTEM),
            workspace=WorkspaceContext(
                workspace_uuid='ws-1',
                membership_uuid=None,
                role='owner',
                permissions=frozenset(),
            ),
        ),
    ],
)
def test_workspace_migration_rejects_non_execution_context(bad_context) -> None:
    with pytest.raises(ValueError, match='trusted execution context'):
        WorkspaceMigration(SimpleNamespace(), bad_context, 'skills-v1')


@pytest.mark.parametrize(
    ('instance_uuid', 'workspace_uuid', 'placement_generation'),
    [
        ('', 'ws-1', 1),
        ('   ', 'ws-1', 1),
        ('inst-1', '', 1),
        ('inst-1', '   ', 1),
        ('inst-1', 'ws-1', True),
        ('inst-1', 'ws-1', False),
        ('inst-1', 'ws-1', 0),
        ('inst-1', 'ws-1', -3),
        ('inst-1', 'ws-1', 1.5),
        ('inst-1', 'ws-1', '1'),
        ('inst-1', 'ws-1', None),
    ],
)
def test_workspace_migration_rejects_invalid_fenced_workspace_fields(
    instance_uuid: str,
    workspace_uuid: str,
    placement_generation,
) -> None:
    ctx = ExecutionContext(
        instance_uuid=instance_uuid,
        workspace_uuid=workspace_uuid,
        placement_generation=placement_generation,
    )
    with pytest.raises(ValueError, match='explicit fenced Workspace'):
        WorkspaceMigration(SimpleNamespace(), ctx, 'skills-v1')


@pytest.mark.parametrize(
    'bad_domain',
    [
        '',
        'Skills-v1',
        '1skills',
        '-skills',
        'skills_v1',
        'skills:v1',
        'skills.v1',
        'a' * 82,
    ],
)
def test_workspace_migration_rejects_invalid_domain(bad_domain: str) -> None:
    with pytest.raises(ValueError, match='Invalid filesystem migration domain'):
        WorkspaceMigration(SimpleNamespace(), _valid_context(), bad_domain)


def test_workspace_migration_accepts_valid_context_and_builds_hashed_key() -> None:
    ctx = _valid_context(instance_uuid='inst-alpha', workspace_uuid='ws-alpha', placement_generation=4)
    domain = 'a' + 'b' * 80
    migration = WorkspaceMigration(SimpleNamespace(), ctx, domain)

    expected_hash = hashlib.sha256(b'inst-alpha').hexdigest()
    assert migration.key == f'{domain}:{expected_hash}'
    assert uuid.UUID(migration.owner).version == 4
    assert migration.completed is False
    assert migration.progress == {}
    assert migration._acquired is False


def test_encode_state_enforces_deterministic_json_no_nan_and_size_limit() -> None:
    encoded = WorkspaceMigration._encode({'b': 2, 'a': '你好'})
    assert encoded == '{"a":"你好","b":2}'

    with pytest.raises(ValueError):
        WorkspaceMigration._encode({'bad': float('nan')})
    with pytest.raises(ValueError):
        WorkspaceMigration._encode({'bad': float('inf')})

    prefix = '{"p":"'
    suffix = '"}'
    overhead = len(prefix.encode()) + len(suffix.encode())
    exact = WorkspaceMigration._encode({'p': 'x' * (_MAX_STATE_BYTES - overhead)})
    assert len(exact.encode()) == _MAX_STATE_BYTES

    with pytest.raises(ValueError, match='exceeds its size limit'):
        WorkspaceMigration._encode({'p': 'x' * (_MAX_STATE_BYTES - overhead + 1)})

    # Multi-byte UTF-8 characters can exceed the byte cap while staying under 1M chars.
    multibyte_chars = (_MAX_STATE_BYTES // 3) + 1
    assert multibyte_chars < _MAX_STATE_BYTES
    with pytest.raises(ValueError, match='exceeds its size limit'):
        WorkspaceMigration._encode({'p': '中' * multibyte_chars})


@pytest.mark.parametrize('corrupt_value', [None, '', '{not-json', 123])
def test_decode_rejects_corrupt_json(corrupt_value) -> None:
    migration = WorkspaceMigration(SimpleNamespace(), _valid_context(), 'skills-v1')
    with pytest.raises(ValueError, match='checkpoint is corrupt'):
        migration._decode(corrupt_value)


@pytest.mark.parametrize(
    'payload',
    [
        [],
        _valid_state(_valid_context(), schema=True),
        _valid_state(_valid_context(), schema=2),
        _valid_state(_valid_context(), instance_uuid='other-inst'),
        _valid_state(_valid_context(), status='unknown'),
        _valid_state(_valid_context(), progress=[]),  # type: ignore[arg-type]
        _valid_state(_valid_context(), status='running', owner='', lease_until=10),
        _valid_state(_valid_context(), status='running', owner=123, lease_until=10),  # type: ignore[arg-type]
        _valid_state(_valid_context(), status='running', owner=None, lease_until=10),
        _valid_state(_valid_context(), status='running', owner='o1', lease_until=0),
        _valid_state(_valid_context(), status='running', owner='o1', lease_until=True),
        _valid_state(_valid_context(), status='running', owner='o1', lease_until=-1),
        _valid_state(_valid_context(), status='running', owner='o1', lease_until='10'),  # type: ignore[arg-type]
        _valid_state(_valid_context(), status='completed', owner='o1', lease_until=0),
        _valid_state(_valid_context(), status='completed', owner=None, lease_until=10),
        _valid_state(_valid_context(), status='pending', owner='o1', lease_until=0),
        _valid_state(_valid_context(), status='failed', owner='o1', lease_until=0),
    ],
)
def test_decode_rejects_invalid_checkpoint_invariants(payload) -> None:
    migration = WorkspaceMigration(SimpleNamespace(), _valid_context(), 'skills-v1')
    with pytest.raises(ValueError, match='checkpoint is invalid'):
        migration._decode(json.dumps(payload))


def test_decode_rejects_non_finite_lease_until() -> None:
    migration = WorkspaceMigration(SimpleNamespace(), _valid_context(), 'skills-v1')
    raw = json.dumps(_valid_state(_valid_context(), status='running', owner='o1', lease_until=10)).replace(
        '"lease_until": 10', '"lease_until": Infinity'
    )
    with pytest.raises(ValueError, match='checkpoint is invalid'):
        migration._decode(raw)


@pytest.mark.parametrize(
    'payload',
    [
        _valid_state(_valid_context(), status='pending', owner=None, lease_until=0),
        _valid_state(_valid_context(), status='failed', owner=None, lease_until=0),
        _valid_state(_valid_context(), status='running', owner='owner-1', lease_until=12345.5),
        _valid_state(_valid_context(), status='completed', owner=None, lease_until=0, progress={'done': 3}),
    ],
)
def test_decode_accepts_valid_checkpoint_states(payload: dict) -> None:
    migration = WorkspaceMigration(SimpleNamespace(), _valid_context(), 'skills-v1')
    assert migration._decode(json.dumps(payload)) == payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'stale_binding',
    [
        SimpleNamespace(instance_uuid='other-inst', workspace_uuid='ws-1', placement_generation=1),
        SimpleNamespace(instance_uuid='inst-1', workspace_uuid='other-ws', placement_generation=1),
        SimpleNamespace(instance_uuid='inst-1', workspace_uuid='ws-1', placement_generation=2),
        SimpleNamespace(instance_uuid='inst-1', workspace_uuid='ws-1'),
    ],
)
async def test_validate_context_rejects_stale_workspace_placement(stale_binding) -> None:
    ctx = _valid_context()
    ap = SimpleNamespace(
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=stale_binding)),
    )
    migration = WorkspaceMigration(ap, ctx, 'skills-v1')
    with pytest.raises(ValueError, match='stale Workspace placement'):
        await migration._validate_context()
    ap.workspace_service.get_execution_binding.assert_awaited_once_with('ws-1', expected_generation=1)


@pytest.mark.asyncio
async def test_now_handles_postgresql_naive_and_aware_timestamps_and_rejects_other_dialects() -> None:
    ctx = _valid_context()
    naive_dt = dt.datetime(2026, 11, 29, 12, 0, 0)
    aware_dt = dt.datetime(2026, 11, 29, 12, 0, 0, tzinfo=dt.timezone.utc)

    for dialect_name, returned_dt in (('postgresql', naive_dt), ('postgresql', aware_dt)):
        engine = SimpleNamespace(dialect=SimpleNamespace(name=dialect_name))
        ap = SimpleNamespace(persistence_mgr=SimpleNamespace(get_db_engine=lambda e=engine: e))
        result = MagicMock()
        result.scalar_one.return_value = returned_dt
        uow = SimpleNamespace(execute=AsyncMock(return_value=result))
        migration = WorkspaceMigration(ap, ctx, 'skills-v1')
        ts = await migration._now(uow)
        assert ts == aware_dt.timestamp()

    unsupported_engine = SimpleNamespace(dialect=SimpleNamespace(name='mysql'))
    ap_bad = SimpleNamespace(persistence_mgr=SimpleNamespace(get_db_engine=lambda: unsupported_engine))
    migration_bad = WorkspaceMigration(ap_bad, ctx, 'skills-v1')
    with pytest.raises(ValueError, match='requires PostgreSQL or SQLite'):
        await migration_bad._now(SimpleNamespace(execute=AsyncMock()))


@pytest.mark.asyncio
async def test_sqlite_lifecycle_checkpoint_transaction_renew_and_completion() -> None:
    ctx = _valid_context()
    ap, engine = await _make_sqlite_app(ctx)
    try:
        migration = WorkspaceMigration(ap, ctx, 'skills-v1')
        assert await migration.checkpoint() is None

        # Calling transaction before acquiring the lease fails closed.
        with pytest.raises(MigrationLeaseLostError, match='no active owner'):
            async with migration.transaction():
                pass

        async with migration as active:
            assert active is migration
            assert migration._acquired is True
            assert migration.completed is False

            running = await migration.checkpoint()
            assert running is not None
            assert running['status'] == 'running'
            assert running['owner'] == migration.owner
            assert running['lease_until'] > 0

            # A second migration instance cannot acquire an active lease.
            contender = WorkspaceMigration(ap, ctx, 'skills-v1')
            with pytest.raises(MigrationBusyError, match='Another Core owns this filesystem migration'):
                async with contender:
                    pytest.fail('Contender must not acquire an active lease')

            async with migration.transaction() as (_uow, progress):
                progress['step'] = 'imported-1'
            assert migration.progress == {'step': 'imported-1'}
            assert migration.completed is False

            await migration.renew()

            async with migration.transaction(complete=True) as (_uow, progress):
                progress['step'] = 'done'
            assert migration.completed is True
            assert migration.progress == {'step': 'done'}

            # Once completed, further write transactions are rejected.
            with pytest.raises(MigrationLeaseLostError, match='no active owner'):
                async with migration.transaction():
                    pass

        finished = await migration.checkpoint()
        assert finished == {
            'schema': 1,
            'instance_uuid': 'inst-1',
            'status': 'completed',
            'owner': None,
            'lease_until': 0,
            'progress': {'step': 'done'},
        }

        key = WorkspaceMigration.checkpoint_key(ctx.instance_uuid, 'skills-v1')
        assert await migration.checkpoint({ctx.workspace_uuid: {key: json.dumps(finished)}}) == finished
        assert await migration.checkpoint({ctx.workspace_uuid: {}}) is None
        with pytest.raises(ValueError, match='invalid'):
            await migration.checkpoint({ctx.workspace_uuid: {key: json.dumps(dict(finished, instance_uuid='other'))}})

        # Re-entering after completion observes completed=True without re-acquiring a lease.
        replay = WorkspaceMigration(ap, ctx, 'skills-v1')
        async with replay:
            assert replay.completed is True
            assert replay._acquired is False
            assert replay.progress == {'step': 'done'}
        assert (await replay.checkpoint())['status'] == 'completed'
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_sqlite_release_paths_pending_failed_and_takeover_after_expiry() -> None:
    ctx = _valid_context()
    ap, engine = await _make_sqlite_app(ctx)
    try:
        # Normal exit without completion resets status to pending and clears owner/lease.
        first = WorkspaceMigration(ap, ctx, 'storage-v1')
        async with first:
            async with first.transaction() as (_uow, progress):
                progress['copied'] = 1
        state = await first.checkpoint()
        assert state['status'] == 'pending'
        assert state['owner'] is None
        assert state['lease_until'] == 0
        assert state['progress'] == {'copied': 1}

        # Exception inside context marks failed with exception class name and propagates error.
        failing = WorkspaceMigration(ap, ctx, 'storage-v1')
        with pytest.raises(RuntimeError, match='disk read failed'):
            async with failing:
                raise RuntimeError('disk read failed')
        failed_state = await failing.checkpoint()
        assert failed_state['status'] == 'failed'
        assert failed_state['owner'] is None
        assert failed_state['lease_until'] == 0
        assert failed_state['failure'] == 'RuntimeError'

        # Re-acquiring after failure clears stale failure field and transitions back to running.
        recovered = WorkspaceMigration(ap, ctx, 'storage-v1')
        async with recovered:
            running_state = await recovered.checkpoint()
            assert running_state['status'] == 'running'
            assert 'failure' not in running_state

            # Simulate lease expiry so a second owner takes over; old owner cannot commit or clobber.
            async with ap.persistence_mgr.tenant_uow(ctx.workspace_uuid) as uow:
                raw = (
                    await uow.execute(
                        sa.select(WorkspaceMetadata.value).where(
                            WorkspaceMetadata.workspace_uuid == ctx.workspace_uuid,
                            WorkspaceMetadata.key == recovered.key,
                        )
                    )
                ).scalar_one()
                expired = json.loads(raw)
                expired['lease_until'] = 1
                await uow.execute(
                    sa.update(WorkspaceMetadata)
                    .where(
                        WorkspaceMetadata.workspace_uuid == ctx.workspace_uuid,
                        WorkspaceMetadata.key == recovered.key,
                    )
                    .values(value=WorkspaceMigration._encode(expired))
                )

            takeover = WorkspaceMigration(ap, ctx, 'storage-v1')
            async with takeover:
                with pytest.raises(MigrationLeaseLostError, match='expired or changed owner'):
                    async with recovered.transaction():
                        pytest.fail('Stale owner must not enter transaction')
                async with takeover.transaction() as (_uow, progress):
                    progress['owner_switched'] = True

            # Exiting `recovered` while another owner holds (or changed) the row must not overwrite it.
            assert (await takeover.checkpoint())['progress']['owner_switched'] is True
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_sqlite_null_checkpoint_value_and_cas_conflict_and_aexit_error_handling(monkeypatch) -> None:
    ctx = _valid_context()
    ap, engine = await _make_sqlite_app(ctx)
    try:
        migration = WorkspaceMigration(ap, ctx, 'null-check')
        async with ap.persistence_mgr.tenant_uow(ctx.workspace_uuid) as uow:
            await uow.execute(
                sa.insert(WorkspaceMetadata).values(
                    workspace_uuid=ctx.workspace_uuid,
                    key=migration.key,
                    value=None,
                )
            )
        with pytest.raises(ValueError, match='checkpoint is corrupt'):
            await migration.checkpoint()

        # CAS conflict raises MigrationLeaseLostError when rowcount != 1.
        async with ap.persistence_mgr.tenant_uow(ctx.workspace_uuid) as uow:
            with pytest.raises(MigrationLeaseLostError, match='ownership changed'):
                await migration._cas(
                    uow,
                    'mismatched-old-value',
                    _valid_state(ctx, status='running', owner=migration.owner, lease_until=_LEASE_SECONDS),
                )

        # __aexit__ re-raises release errors on clean exit, but logs and preserves body exception on error exit.
        clean_fail = WorkspaceMigration(ap, ctx, 'aexit-clean')
        await clean_fail.__aenter__()
        monkeypatch.setattr(clean_fail, '_cas', AsyncMock(side_effect=RuntimeError('release db error')))
        with pytest.raises(RuntimeError, match='release db error'):
            await clean_fail.__aexit__(None, None, None)

        ap.logger = MagicMock()
        body_fail = WorkspaceMigration(ap, ctx, 'aexit-body')
        await body_fail.__aenter__()
        monkeypatch.setattr(body_fail, '_cas', AsyncMock(side_effect=RuntimeError('release db error')))
        await body_fail.__aexit__(ValueError, ValueError('body failure'), None)
        ap.logger.exception.assert_called_once_with('Failed to release filesystem migration owner')
        assert legacy_migration._LEASE_SECONDS == 300
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_first_checkpoint_insert_preserves_a_concurrent_completion(monkeypatch):
    ctx = _valid_context()
    ap, engine = await _make_sqlite_app(ctx)
    try:
        original = WorkspaceMigration(ap, ctx, 'skills-v1')
        async with original:
            async with original.transaction(complete=True) as (_, progress):
                progress['files'] = 3

        contender = WorkspaceMigration(ap, ctx, 'skills-v1')
        read = contender._read

        async def initially_missing(uow):
            monkeypatch.setattr(contender, '_read', read)
            return None

        monkeypatch.setattr(contender, '_read', initially_missing)
        async with contender:
            assert contender.completed
            assert contender.progress == {'files': 3}
    finally:
        await engine.dispose()
