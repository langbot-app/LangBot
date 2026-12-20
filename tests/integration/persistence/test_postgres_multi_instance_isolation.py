"""Real PostgreSQL contract for two persistence instances and tenant isolation."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner.event_log_store import EventLogStore
from langbot.pkg.agent.runner.persistent_state_store import PersistentStateStore
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.agent.runner.transcript_store import TranscriptStore
from langbot.pkg.entity.persistence.apikey import ApiKey
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.monitoring import MonitoringMessage, MonitoringSession
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.rag import Chunk, File, KnowledgeBase
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceMessageUsageDaily
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.persistence.tenant_uow import TenantScopeRequiredError


pytestmark = [
    pytest.mark.postgres,
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.asyncio,
]

WORKSPACE_A = '00000000-0000-0000-0000-0000000000a1'
WORKSPACE_B = '00000000-0000-0000-0000-0000000000b2'
INSTANCE_UUID = 'multi-instance-isolation'


def _application(url: sa.engine.URL, logger_name: str) -> SimpleNamespace:
    return SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'database': {
                    'use': 'postgresql',
                    'postgresql': {
                        'host': url.host,
                        'port': url.port,
                        'user': url.username,
                        'password': url.password,
                        'database': url.database,
                    },
                }
            }
        ),
        logger=logging.getLogger(logger_name),
    )


@pytest_asyncio.fixture
async def manager_pair():
    postgres_url = os.environ.get('TEST_POSTGRES_URL')
    if not postgres_url:
        pytest.skip('TEST_POSTGRES_URL is required (disposable PostgreSQL)')

    from langbot.pkg.persistence import mgr as mgr_module
    from langbot.pkg.persistence.databases.postgresql import PostgreSQLDatabaseManager
    from langbot.pkg.utils import constants

    patch = pytest.MonkeyPatch()
    patch.setattr(mgr_module.database, 'preregistered_managers', [PostgreSQLDatabaseManager])
    patch.setattr(constants, 'instance_id', INSTANCE_UUID)

    base_url = sa.engine.make_url(postgres_url)
    admin = create_async_engine(base_url, isolation_level='AUTOCOMMIT')
    database_name = f'lb_multi_instance_{uuid.uuid4().hex[:12]}'
    runtime_role = f'lb_multi_runtime_{uuid.uuid4().hex[:12]}'
    runtime_password = f'Test{uuid.uuid4().hex}'
    quote = admin.dialect.identifier_preparer.quote
    release_manager = manager_a = manager_b = None
    database_created = role_created = False

    try:
        async with admin.connect() as conn:
            await conn.execute(sa.text(f'CREATE DATABASE {quote(database_name)}'))
            database_created = True
            await conn.execute(
                sa.text(
                    f"CREATE ROLE {quote(runtime_role)} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD '{runtime_password}'"
                )
            )
            role_created = True

        database_url = base_url.set(database=database_name)
        release_app = _application(database_url, 'multi-instance-release')
        release_manager = PersistenceManager(release_app, mode=PersistenceMode.RELEASE_MIGRATION)
        release_app.persistence_mgr = release_manager
        await release_manager.initialize()

        async with release_manager.get_db_engine().begin() as conn:
            await conn.execute(
                sa.insert(Workspace),
                [
                    {
                        'uuid': WORKSPACE_A,
                        'instance_uuid': INSTANCE_UUID,
                        'name': 'Tenant A',
                        'slug': 'tenant-a',
                        'source': 'cloud_projection',
                    },
                    {
                        'uuid': WORKSPACE_B,
                        'instance_uuid': INSTANCE_UUID,
                        'name': 'Tenant B',
                        'slug': 'tenant-b',
                        'source': 'cloud_projection',
                    },
                ],
            )
            table_names = release_manager._runtime_business_table_names()
            quoted_tables = ', '.join(f'public.{quote(name)}' for name in table_names)
            await conn.execute(sa.text(f'GRANT CONNECT ON DATABASE {quote(database_name)} TO {quote(runtime_role)}'))
            await conn.execute(sa.text(f'GRANT USAGE ON SCHEMA public TO {quote(runtime_role)}'))
            await conn.execute(
                sa.text(f'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {quoted_tables} TO {quote(runtime_role)}')
            )
            await conn.execute(sa.text(f'GRANT SELECT ON TABLE public.alembic_version TO {quote(runtime_role)}'))
            sequence_names = await release_manager._runtime_business_sequence_names(conn, table_names)
            if sequence_names:
                quoted_sequences = ', '.join(f'public.{quote(name)}' for name in sequence_names)
                await conn.execute(
                    sa.text(f'GRANT USAGE, SELECT ON SEQUENCE {quoted_sequences} TO {quote(runtime_role)}')
                )

        runtime_url = database_url.set(username=runtime_role, password=runtime_password)
        manager_a_app = _application(runtime_url, 'multi-instance-a')
        manager_b_app = _application(runtime_url, 'multi-instance-b')
        manager_a = PersistenceManager(manager_a_app, mode=PersistenceMode.CLOUD_RUNTIME)
        manager_b = PersistenceManager(manager_b_app, mode=PersistenceMode.CLOUD_RUNTIME)
        manager_a_app.persistence_mgr = manager_a
        manager_b_app.persistence_mgr = manager_b
        await asyncio.gather(manager_a.initialize(), manager_b.initialize())
        yield manager_a, manager_b, runtime_role
    finally:
        cleanup_errors: list[Exception] = []
        for manager in (manager_a, manager_b, release_manager):
            if manager is None:
                continue
            try:
                await manager.shutdown()
            except Exception as exc:  # pragma: no cover - cleanup failure is environment-specific
                cleanup_errors.append(exc)
        try:
            async with admin.connect() as conn:
                if database_created:
                    await conn.execute(sa.text(f'DROP DATABASE {quote(database_name)} WITH (FORCE)'))
                if role_created:
                    await conn.execute(sa.text(f'DROP ROLE IF EXISTS {quote(runtime_role)}'))
        except Exception as exc:  # pragma: no cover - cleanup failure is environment-specific
            cleanup_errors.append(exc)
        try:
            await admin.dispose()
        except Exception as exc:  # pragma: no cover - cleanup failure is environment-specific
            cleanup_errors.append(exc)
        finally:
            patch.undo()
        if cleanup_errors:
            raise RuntimeError('PostgreSQL isolation fixture cleanup failed') from cleanup_errors[0]


async def _seed_workspace(manager: PersistenceManager, workspace_uuid: str, label: str) -> None:
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    bot_uuid = f'{label}-bot'
    pipeline_uuid = f'{label}-pipeline'
    knowledge_base_uuid = f'{label}-knowledge-base'
    file_uuid = f'{label}-document'
    digest = hashlib.sha256(label.encode()).hexdigest()

    async with manager.tenant_uow(workspace_uuid) as uow:
        await uow.execute(sa.insert(WorkspaceMetadata).values(workspace_uuid=workspace_uuid, key='theme', value=label))
        await uow.execute(
            sa.insert(Bot).values(
                uuid=bot_uuid,
                workspace_uuid=workspace_uuid,
                name='shared-bot',
                description=label,
                adapter='http',
                adapter_config={},
            )
        )
        await uow.execute(
            sa.insert(LegacyPipeline).values(
                uuid=pipeline_uuid,
                workspace_uuid=workspace_uuid,
                name='shared-pipeline',
                description=label,
                for_version='test',
                stages=[],
                config={},
            )
        )
        await uow.execute(
            sa.insert(KnowledgeBase).values(
                uuid=knowledge_base_uuid,
                workspace_uuid=workspace_uuid,
                name='shared-knowledge-base',
            )
        )
        await uow.execute(
            sa.insert(File).values(
                uuid=file_uuid,
                workspace_uuid=workspace_uuid,
                kb_id=knowledge_base_uuid,
                file_name=f'{label}.txt',
                extension='txt',
                status='completed',
            )
        )
        await uow.execute(
            sa.insert(Chunk).values(
                uuid=f'{label}-chunk',
                workspace_uuid=workspace_uuid,
                file_id=file_uuid,
                text=f'{label} document',
            )
        )
        await uow.execute(
            sa.insert(PluginSetting).values(
                workspace_uuid=workspace_uuid,
                plugin_author='langbot.test',
                plugin_name='isolation',
                artifact_digest=digest,
                config={'tenant': label},
            )
        )
        await uow.execute(
            sa.insert(ApiKey).values(
                workspace_uuid=workspace_uuid,
                name='shared-key',
                key_hash=digest,
                scopes=['read'],
            )
        )
        await uow.execute(
            sa.insert(MonitoringSession).values(
                workspace_uuid=workspace_uuid,
                bot_id=bot_uuid,
                session_id='shared-session',
                bot_name='shared-bot',
                pipeline_id=pipeline_uuid,
                pipeline_name='shared-pipeline',
                start_time=now,
                last_activity=now,
            )
        )
        await uow.execute(
            sa.insert(MonitoringMessage).values(
                id=f'{label}-message',
                workspace_uuid=workspace_uuid,
                timestamp=now,
                bot_id=bot_uuid,
                bot_name='shared-bot',
                pipeline_id=pipeline_uuid,
                pipeline_name='shared-pipeline',
                message_content=f'{label} message',
                session_id='shared-session',
                status='success',
                level='info',
                role='user',
            )
        )
        await uow.execute(
            sa.insert(WorkspaceMessageUsageDaily).values(
                workspace_uuid=workspace_uuid,
                usage_date=dt.date(2026, 11, 29),
                message_count=1 if label == 'tenant-a' else 2,
            )
        )


async def _seed_store_records(manager: PersistenceManager, workspace_uuid: str, label: str) -> None:
    """Seed Store-owned tables through the same production paths as runtime code.

    These five tables intentionally have no PostgreSQL FORCE RLS. Their tenant
    boundary is the application Store contract, unlike the ORM entities seeded
    by ``_seed_workspace`` above, which rely on database RLS.
    """

    engine = manager.get_db_engine()
    bot_uuid = f'{label}-bot'
    run_id = f'{label}-run'
    await RunLedgerStore(engine).create_run(
        run_id=run_id,
        event_id=f'{label}-event',
        binding_id=f'{label}-binding',
        runner_id='runner:test',
        conversation_id='shared-session',
        workspace_id=workspace_uuid,
        bot_id=bot_uuid,
        status='completed',
    )
    await RunLedgerStore(engine).append_event(
        run_id=run_id,
        sequence=1,
        event_type='run.completed',
        data={'tenant': label},
    )
    await EventLogStore(engine).append_event(
        event_id=f'{label}-event',
        event_type='message.received',
        source='test',
        bot_id=bot_uuid,
        workspace_id=workspace_uuid,
        conversation_id='shared-session',
        runner_id='runner:test',
        input_summary=f'{label} event',
    )
    await TranscriptStore(engine).append_transcript(
        transcript_id=f'{label}-transcript',
        event_id=f'{label}-event',
        conversation_id='shared-session',
        role='user',
        bot_id=bot_uuid,
        workspace_id=workspace_uuid,
        content=f'{label} transcript',
        run_id=run_id,
        runner_id='runner:test',
    )
    await PersistentStateStore(engine).state_set(
        scope_key=f'conversation:{workspace_uuid}:shared-session',
        state_key='persistent_state.value',
        value={'tenant': label},
        runner_id='runner:test',
        binding_identity=f'{label}:binding',
        scope='conversation',
        context={
            'bot_id': bot_uuid,
            'workspace_id': workspace_uuid,
            'conversation_id': 'shared-session',
        },
    )


async def _tenant_snapshot(manager: PersistenceManager, workspace_uuid: str) -> dict[str, list[object]]:
    """Read FORCE-RLS entities without tenant predicates to prove DB isolation."""

    async with manager.tenant_uow(workspace_uuid) as uow:
        return {
            'metadata': [
                tuple(row)
                for row in (await uow.execute(sa.select(WorkspaceMetadata.key, WorkspaceMetadata.value))).all()
            ],
            'bots': [tuple(row) for row in (await uow.execute(sa.select(Bot.uuid, Bot.description))).all()],
            'pipelines': [
                tuple(row)
                for row in (await uow.execute(sa.select(LegacyPipeline.uuid, LegacyPipeline.description))).all()
            ],
            'knowledge': [
                tuple(row) for row in (await uow.execute(sa.select(KnowledgeBase.uuid, KnowledgeBase.name))).all()
            ],
            'documents': [tuple(row) for row in (await uow.execute(sa.select(File.uuid, File.file_name))).all()],
            'chunks': [tuple(row) for row in (await uow.execute(sa.select(Chunk.uuid, Chunk.text))).all()],
            'sessions': [
                tuple(row)
                for row in (await uow.execute(sa.select(MonitoringSession.session_id, MonitoringSession.bot_id))).all()
            ],
            'messages': [
                tuple(row)
                for row in (await uow.execute(sa.select(MonitoringMessage.id, MonitoringMessage.message_content))).all()
            ],
            'plugins': [
                tuple(row)
                for row in (await uow.execute(sa.select(PluginSetting.plugin_name, PluginSetting.config))).all()
            ],
            'api_keys': [tuple(row) for row in (await uow.execute(sa.select(ApiKey.name, ApiKey.key_hash))).all()],
            'quota': [
                (
                    await uow.execute(
                        sa.select(WorkspaceMessageUsageDaily.message_count).order_by(
                            WorkspaceMessageUsageDaily.usage_date
                        )
                    )
                ).scalar_one(),
            ],
        }


async def _store_snapshot(manager: PersistenceManager, workspace_uuid: str, label: str) -> dict[str, object]:
    """Read application-layer Store entities through production Store methods."""

    engine = manager.get_db_engine()
    run_store = RunLedgerStore(engine)
    event_store = EventLogStore(engine)
    transcript_store = TranscriptStore(engine)
    state_store = PersistentStateStore(engine)
    runs, _, _, total = await run_store.list_runs(
        conversation_id='shared-session',
        workspace_id=workspace_uuid,
        bot_id=f'{label}-bot',
    )
    run_events, _, _, _ = await run_store.page_run_events(run_id=f'{label}-run')
    events, _, _ = await event_store.page_events(
        conversation_id='shared-session',
        workspace_id=workspace_uuid,
        bot_id=f'{label}-bot',
    )
    transcripts, _, _, _ = await transcript_store.page_transcript(
        conversation_id='shared-session',
        workspace_id=workspace_uuid,
        bot_id=f'{label}-bot',
    )
    scope_key = f'conversation:{workspace_uuid}:shared-session'
    state_value = await state_store.state_get(scope_key, 'persistent_state.value')
    state_keys, has_more = await state_store.state_list(scope_key)
    return {
        'runs': [(run['run_id'], run['workspace_id'], run['conversation_id']) for run in runs],
        'run_total': total,
        'run_events': [(event['run_id'], event['type'], event['data']) for event in run_events],
        'events': [(event['event_id'], event['workspace_id'], event['input_summary']) for event in events],
        'transcripts': [
            (item['transcript_id'], item['workspace_id'], item['conversation_id'], item['content'])
            for item in transcripts
        ],
        'state': (state_keys, has_more, state_value),
    }


async def _assert_pool_health(manager: PersistenceManager) -> None:
    stats = manager.get_resource_stats()
    assert stats['timeouts_total'] == 0
    assert stats['checked_out'] == 0


async def _assert_database_scope_contract(manager: PersistenceManager) -> None:
    """Prove which tables use PostgreSQL RLS and which rely on application Stores."""

    rls_tables = ('bots', 'knowledge_bases', 'monitoring_sessions', 'workspace_metadata')
    store_tables = ('agent_run', 'agent_run_event', 'event_log', 'transcript', 'runner_state')
    query = sa.text(
        'SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity '
        'FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace '
        'WHERE n.nspname = current_schema() AND c.relname IN :names'
    ).bindparams(sa.bindparam('names', expanding=True))
    async with manager.get_db_engine().connect() as conn:
        rows = (await conn.execute(query, {'names': (*rls_tables, *store_tables)})).all()
    states = {row.relname: (bool(row.relrowsecurity), bool(row.relforcerowsecurity)) for row in rows}
    assert all(states[name] == (True, True) for name in rls_tables)
    assert all(states[name] == (False, False) for name in store_tables)


@pytest.mark.contract('multi_instance_isolation')
async def test_plugin_tombstones_remain_tenant_scoped(manager_pair):
    from langbot.pkg.persistence.plugin_idle import active_at, touch
    from langbot.pkg.operation_trace.service import WorkspaceSettingsService
    from langbot.pkg.plugin import tombstone

    manager, other, _ = manager_pair
    for scope in (WORKSPACE_A, WORKSPACE_B):
        await _seed_workspace(manager, scope, scope[-2:])
    async with manager.tenant_uow(WORKSPACE_A) as uow:
        timestamp = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(days=4)
        await touch(uow, WORKSPACE_A, timestamp)
    execution = SimpleNamespace(workspace_uuid=WORKSPACE_A)
    app = SimpleNamespace(
        deployment=SimpleNamespace(mode='cloud'),
        persistence_mgr=manager,
        workspace_settings_service=WorkspaceSettingsService,
        instance_config=SimpleNamespace(data={'plugin': {'tombstone': {'enabled': True}}}),
        entitlement_resolver=SimpleNamespace(
            resolve=AsyncMock(
                return_value=SimpleNamespace(
                    limits={'plugins.idle_tombstone_days': 3},
                    limit=lambda _: 2,
                )
            )
        ),
        plugin_connector=AsyncMock(),
    )
    assert await tombstone.sweep_one(app, execution, dry_run=False) == 1
    async with other.tenant_uow(WORKSPACE_B) as uow:
        assert (await uow.execute(sa.select(PluginSetting.tombstoned_at))).scalar_one() is None
        assert await active_at(uow, WORKSPACE_A) is None
    async with other.tenant_uow(WORKSPACE_A) as uow:
        assert (await uow.execute(sa.select(PluginSetting.tombstoned_at))).scalar_one() is not None
        assert await active_at(uow, WORKSPACE_A) == timestamp

    async def sweep_from_other_core(*args):
        scanner = SimpleNamespace(**vars(app))
        scanner.persistence_mgr = other
        assert await tombstone.sweep_one(scanner, execution, dry_run=False) == 0

    app.plugin_connector._wait_for_installed_plugin_ready.side_effect = sweep_from_other_core
    await tombstone.restore(app, execution)
    app.plugin_connector._wait_for_installed_plugin_ready.assert_awaited_once()
    assert await tombstone.sweep_one(app, execution, dry_run=True) == 0
    async with other.tenant_uow(WORKSPACE_A) as uow:
        assert (await uow.execute(sa.select(PluginSetting.tombstoned_at))).scalar_one() is None


@pytest.mark.contract('multi_instance_isolation')
async def test_sweep_preserves_a_guard_renewed_by_another_core(manager_pair):
    from langbot.pkg.persistence.plugin_idle import RESTORING_PREFIX, sweep_blocked, update_restore_guard
    from langbot.pkg.persistence.workspace_metadata import get_workspace_metadata, upsert_workspace_metadata

    scanner, owner, _ = manager_pair
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    old, renewed = now - dt.timedelta(hours=1), now + dt.timedelta(hours=1)
    key = RESTORING_PREFIX + 'in-flight'
    async with owner.tenant_uow(WORKSPACE_A) as uow:
        await upsert_workspace_metadata(uow, WORKSPACE_A, key, old.isoformat())

    async with scanner.tenant_uow(WORKSPACE_A) as scan:

        async def interleave(statement):
            # The scan saw an expired guard. Renew it before the cleanup write.
            if statement.is_delete:
                async with owner.tenant_uow(WORKSPACE_A) as uow:
                    await update_restore_guard(uow, WORKSPACE_A, key, expires=renewed)
            return await scan.execute(statement)

        assert await sweep_blocked(
            SimpleNamespace(execute=interleave), WORKSPACE_A, last_active=old, now=now, dry_run=False
        )
    async with owner.tenant_uow(WORKSPACE_A) as uow:
        assert await get_workspace_metadata(uow, WORKSPACE_A, key) == renewed.isoformat()


@pytest.mark.contract('multi_instance_isolation')
async def test_two_persistence_instances_keep_tenants_isolated_and_visible_after_commit(manager_pair):
    manager_a, manager_b, runtime_role = manager_pair
    assert manager_a.get_db_engine() is not manager_b.get_db_engine()
    for manager in (manager_a, manager_b):
        async with manager.get_db_engine().connect() as conn:
            identity = (
                await conn.execute(
                    sa.text(
                        'SELECT current_user, r.rolsuper, r.rolbypassrls '
                        'FROM pg_roles AS r WHERE r.rolname = current_user'
                    )
                )
            ).one()
            assert identity == (runtime_role, False, False)
    await _assert_database_scope_contract(manager_a)
    await asyncio.gather(
        _seed_workspace(manager_a, WORKSPACE_A, 'tenant-a'),
        _seed_workspace(manager_a, WORKSPACE_B, 'tenant-b'),
        _seed_store_records(manager_a, WORKSPACE_A, 'tenant-a'),
        _seed_store_records(manager_b, WORKSPACE_B, 'tenant-b'),
    )

    assert (await _tenant_snapshot(manager_b, WORKSPACE_A)) == {
        'metadata': [('theme', 'tenant-a')],
        'bots': [('tenant-a-bot', 'tenant-a')],
        'pipelines': [('tenant-a-pipeline', 'tenant-a')],
        'knowledge': [('tenant-a-knowledge-base', 'shared-knowledge-base')],
        'documents': [('tenant-a-document', 'tenant-a.txt')],
        'chunks': [('tenant-a-chunk', 'tenant-a document')],
        'sessions': [('shared-session', 'tenant-a-bot')],
        'messages': [('tenant-a-message', 'tenant-a message')],
        'plugins': [('isolation', {'tenant': 'tenant-a'})],
        'api_keys': [('shared-key', hashlib.sha256(b'tenant-a').hexdigest())],
        'quota': [1],
    }
    store_a = await _store_snapshot(manager_b, WORKSPACE_A, 'tenant-a')
    assert store_a == {
        'runs': [('tenant-a-run', WORKSPACE_A, 'shared-session')],
        'run_total': 1,
        'run_events': [('tenant-a-run', 'run.completed', {'tenant': 'tenant-a'})],
        'events': [('tenant-a-event', WORKSPACE_A, 'tenant-a event')],
        'transcripts': [('tenant-a-transcript', WORKSPACE_A, 'shared-session', 'tenant-a transcript')],
        'state': (['persistent_state.value'], False, {'tenant': 'tenant-a'}),
    }
    snapshot_b = await _tenant_snapshot(manager_b, WORKSPACE_B)
    assert snapshot_b == {
        'metadata': [('theme', 'tenant-b')],
        'bots': [('tenant-b-bot', 'tenant-b')],
        'pipelines': [('tenant-b-pipeline', 'tenant-b')],
        'knowledge': [('tenant-b-knowledge-base', 'shared-knowledge-base')],
        'documents': [('tenant-b-document', 'tenant-b.txt')],
        'chunks': [('tenant-b-chunk', 'tenant-b document')],
        'sessions': [('shared-session', 'tenant-b-bot')],
        'messages': [('tenant-b-message', 'tenant-b message')],
        'plugins': [('isolation', {'tenant': 'tenant-b'})],
        'api_keys': [('shared-key', hashlib.sha256(b'tenant-b').hexdigest())],
        'quota': [2],
    }
    assert await _store_snapshot(manager_a, WORKSPACE_B, 'tenant-b') == {
        'runs': [('tenant-b-run', WORKSPACE_B, 'shared-session')],
        'run_total': 1,
        'run_events': [('tenant-b-run', 'run.completed', {'tenant': 'tenant-b'})],
        'events': [('tenant-b-event', WORKSPACE_B, 'tenant-b event')],
        'transcripts': [('tenant-b-transcript', WORKSPACE_B, 'shared-session', 'tenant-b transcript')],
        'state': (['persistent_state.value'], False, {'tenant': 'tenant-b'}),
    }

    async with manager_a.tenant_uow(WORKSPACE_A) as uow:
        denied_update = await uow.execute(
            sa.update(Bot).where(Bot.uuid == 'tenant-b-bot').values(description='wrong-tenant')
        )
        denied_delete = await uow.execute(
            sa.delete(KnowledgeBase).where(KnowledgeBase.uuid == 'tenant-b-knowledge-base')
        )
        denied_quota_update = await uow.execute(
            sa.update(WorkspaceMessageUsageDaily)
            .where(WorkspaceMessageUsageDaily.workspace_uuid == WORKSPACE_B)
            .values(message_count=99)
        )
        denied_quota_delete = await uow.execute(
            sa.delete(WorkspaceMessageUsageDaily).where(WorkspaceMessageUsageDaily.workspace_uuid == WORKSPACE_B)
        )
        assert denied_update.rowcount == denied_delete.rowcount == 0
        assert denied_quota_update.rowcount == denied_quota_delete.rowcount == 0
    with pytest.raises(sa.exc.DBAPIError):
        async with manager_a.tenant_uow(WORKSPACE_A) as uow:
            await uow.execute(
                sa.insert(Bot).values(
                    uuid='cross-tenant-bot',
                    workspace_uuid=WORKSPACE_B,
                    name='cross-tenant',
                    description='must fail',
                    adapter='http',
                    adapter_config={},
                )
            )
    with pytest.raises(TenantScopeRequiredError):
        await manager_a.execute_async(sa.select(Bot.uuid))

    async with manager_a.tenant_uow(WORKSPACE_A) as uow:
        await uow.execute(sa.update(Bot).where(Bot.name == 'shared-bot').values(description='updated-a'))
        await uow.execute(sa.delete(KnowledgeBase).where(KnowledgeBase.name == 'shared-knowledge-base'))
    async with manager_b.tenant_uow(WORKSPACE_B) as uow:
        own_update = await uow.execute(sa.update(Bot).where(Bot.name == 'shared-bot').values(description='updated-b'))
        own_delete = await uow.execute(sa.delete(KnowledgeBase).where(KnowledgeBase.name == 'shared-knowledge-base'))
        own_quota_update = await uow.execute(
            sa.update(WorkspaceMessageUsageDaily)
            .where(WorkspaceMessageUsageDaily.workspace_uuid == WORKSPACE_B)
            .values(message_count=3)
        )
        assert own_update.rowcount == own_delete.rowcount == own_quota_update.rowcount == 1
    async with manager_b.tenant_uow(WORKSPACE_B) as uow:
        assert (await uow.execute(sa.select(Bot.description))).scalars().all() == ['updated-b']
        assert (await uow.execute(sa.select(KnowledgeBase.uuid))).scalars().all() == []
        assert (await uow.execute(sa.select(WorkspaceMessageUsageDaily.message_count))).scalar_one() == 3
    async with manager_b.tenant_uow(WORKSPACE_A) as uow:
        assert (await uow.execute(sa.select(Bot.description))).scalars().all() == ['updated-a']
        assert (await uow.execute(sa.select(KnowledgeBase.uuid))).scalars().all() == []
        assert (await uow.execute(sa.select(WorkspaceMessageUsageDaily.message_count))).scalar_one() == 1
    assert await EventLogStore(manager_a.get_db_engine()).get_event('tenant-a-event')
    with pytest.raises(ValueError, match='cannot be reused across Workspaces'):
        await EventLogStore(manager_b.get_db_engine()).append_event(
            event_id='tenant-a-event',
            event_type='message.received',
            source='test',
            bot_id='tenant-b-bot',
            workspace_id=WORKSPACE_B,
            conversation_id='shared-session',
        )
    await _assert_pool_health(manager_a)
    await _assert_pool_health(manager_b)


@pytest.mark.contract('multi_instance_concurrency')
async def test_two_persistence_instances_commit_parallel_state_updates_without_deadlock(manager_pair):
    manager_a, manager_b, _ = manager_pair
    await asyncio.gather(
        _seed_workspace(manager_a, WORKSPACE_A, 'tenant-a'),
        _seed_workspace(manager_a, WORKSPACE_B, 'tenant-b'),
        _seed_store_records(manager_a, WORKSPACE_A, 'tenant-a'),
        _seed_store_records(manager_b, WORKSPACE_B, 'tenant-b'),
    )

    async def update_metadata(manager: PersistenceManager, key: str, value: str) -> None:
        async with manager.tenant_uow(WORKSPACE_A) as uow:
            statement = pg_insert(WorkspaceMetadata).values(
                workspace_uuid=WORKSPACE_A,
                key=key,
                value=value,
            )
            await uow.execute(
                statement.on_conflict_do_update(
                    index_elements=[WorkspaceMetadata.workspace_uuid, WorkspaceMetadata.key],
                    set_={'value': statement.excluded.value},
                )
            )

    async def update_state(store: PersistentStateStore, workspace_uuid: str, value: str) -> None:
        succeeded, error = await store.state_set(
            scope_key=f'conversation:{workspace_uuid}:shared-session',
            state_key='persistent_state.value',
            value={'winner': value},
            runner_id='runner:test',
            binding_identity=f'{workspace_uuid}:binding',
            scope='conversation',
            context={'workspace_id': workspace_uuid, 'conversation_id': 'shared-session'},
        )
        assert succeeded is True
        assert error is None

    state_store_a = PersistentStateStore(manager_a.get_db_engine())
    state_store_b = PersistentStateStore(manager_b.get_db_engine())

    await asyncio.wait_for(
        asyncio.gather(
            update_metadata(manager_a, 'parallel-a', 'a'),
            update_metadata(manager_b, 'parallel-b', 'b'),
            update_metadata(manager_a, 'theme', 'winner-a'),
            update_metadata(manager_b, 'theme', 'winner-b'),
            update_state(state_store_a, WORKSPACE_A, 'a1'),
            update_state(state_store_b, WORKSPACE_A, 'a2'),
            update_state(state_store_a, WORKSPACE_B, 'b1'),
            update_state(state_store_b, WORKSPACE_B, 'b2'),
        ),
        timeout=10,
    )
    async with manager_a.tenant_uow(WORKSPACE_A) as uow:
        values = dict((await uow.execute(sa.select(WorkspaceMetadata.key, WorkspaceMetadata.value))).all())
    assert values['parallel-a'] == 'a'
    assert values['parallel-b'] == 'b'
    assert values['theme'] in {'winner-a', 'winner-b'}
    state_a = await state_store_b.state_get(f'conversation:{WORKSPACE_A}:shared-session', 'persistent_state.value')
    state_b = await state_store_a.state_get(f'conversation:{WORKSPACE_B}:shared-session', 'persistent_state.value')
    assert state_a in ({'winner': 'a1'}, {'winner': 'a2'})
    assert state_b in ({'winner': 'b1'}, {'winner': 'b2'})
    assert (
        await state_store_b.state_get(f'conversation:{WORKSPACE_B}:shared-session', 'persistent_state.value') == state_b
    )
    assert (
        await state_store_a.state_get(f'conversation:{WORKSPACE_A}:shared-session', 'persistent_state.value') == state_a
    )
    await _assert_pool_health(manager_a)
    await _assert_pool_health(manager_b)
