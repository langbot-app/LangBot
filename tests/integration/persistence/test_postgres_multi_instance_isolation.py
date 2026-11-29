"""Real PostgreSQL contract for two persistence instances and tenant isolation."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import os
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.agent_run import AgentRun, AgentRunEvent
from langbot.pkg.entity.persistence.apikey import ApiKey
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.event_log import EventLog
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.monitoring import MonitoringMessage, MonitoringSession
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.rag import Chunk, File, KnowledgeBase
from langbot.pkg.entity.persistence.runner_state import RunnerState
from langbot.pkg.entity.persistence.transcript import Transcript
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceMessageUsageDaily
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode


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
                    f"CREATE ROLE {quote(runtime_role)} LOGIN NOSUPERUSER NOBYPASSRLS "
                    f"PASSWORD '{runtime_password}'"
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
        yield manager_a, manager_b
    finally:
        for manager in (manager_a, manager_b, release_manager):
            if manager is not None:
                await manager.shutdown()
        async with admin.connect() as conn:
            if database_created:
                await conn.execute(sa.text(f'DROP DATABASE {quote(database_name)} WITH (FORCE)'))
            if role_created:
                await conn.execute(sa.text(f'DROP ROLE IF EXISTS {quote(runtime_role)}'))
        await admin.dispose()
        patch.undo()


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
                message_count=1,
            )
        )
        await uow.execute(
            sa.insert(AgentRun).values(
                run_id=f'{label}-run',
                runner_id='runner:test',
                workspace_id=workspace_uuid,
                bot_id=bot_uuid,
                conversation_id='shared-session',
                status='completed',
                priority=0,
                dispatch_attempts=0,
            )
        )
        await uow.execute(
            sa.insert(AgentRunEvent).values(
                run_id=f'{label}-run',
                sequence=1,
                type='run.completed',
                data_json=f'{{"tenant":"{label}"}}',
            )
        )
        await uow.execute(
            sa.insert(EventLog).values(
                event_id=f'{label}-event',
                event_type='message.received',
                source='test',
                workspace_id=workspace_uuid,
                bot_id=bot_uuid,
                conversation_id='shared-session',
            )
        )
        await uow.execute(
            sa.insert(Transcript).values(
                transcript_id=f'{label}-transcript',
                event_id=f'{label}-event',
                bot_id=bot_uuid,
                workspace_id=workspace_uuid,
                conversation_id='shared-session',
                role='user',
                item_type='message',
                content=f'{label} transcript',
                seq=1,
            )
        )
        await uow.execute(
            sa.insert(RunnerState).values(
                runner_id='runner:test',
                binding_identity=f'{label}:binding',
                scope='conversation',
                scope_key=f'{label}:shared-session',
                state_key='persistent_state.value',
                value_json=f'{{"tenant":"{label}"}}',
                workspace_id=workspace_uuid,
                bot_id=bot_uuid,
                conversation_id='shared-session',
            )
        )


async def _tenant_snapshot(manager: PersistenceManager, workspace_uuid: str) -> dict[str, list[str]]:
    async with manager.tenant_uow(workspace_uuid) as uow:
        return {
            'metadata': list((await uow.execute(sa.select(WorkspaceMetadata.key))).scalars()),
            'bots': list((await uow.execute(sa.select(Bot.uuid))).scalars()),
            'pipelines': list((await uow.execute(sa.select(LegacyPipeline.uuid))).scalars()),
            'knowledge': list((await uow.execute(sa.select(KnowledgeBase.uuid))).scalars()),
            'documents': list((await uow.execute(sa.select(File.uuid))).scalars()),
            'sessions': list((await uow.execute(sa.select(MonitoringSession.session_id))).scalars()),
            'messages': list((await uow.execute(sa.select(MonitoringMessage.id))).scalars()),
            'plugins': list((await uow.execute(sa.select(PluginSetting.plugin_name))).scalars()),
            'api_keys': list((await uow.execute(sa.select(ApiKey.name))).scalars()),
            'agent_runs': list(
                (
                    await uow.execute(
                        sa.select(AgentRun.run_id).where(AgentRun.workspace_id == workspace_uuid)
                    )
                ).scalars()
            ),
            'run_events': list(
                (
                    await uow.execute(
                        sa.select(AgentRunEvent.run_id)
                        .join(AgentRun, AgentRun.run_id == AgentRunEvent.run_id)
                        .where(AgentRun.workspace_id == workspace_uuid)
                    )
                ).scalars()
            ),
            'event_log': list(
                (
                    await uow.execute(
                        sa.select(EventLog.event_id).where(EventLog.workspace_id == workspace_uuid)
                    )
                ).scalars()
            ),
            'transcripts': list(
                (
                    await uow.execute(
                        sa.select(Transcript.transcript_id).where(Transcript.workspace_id == workspace_uuid)
                    )
                ).scalars()
            ),
            'persistent_state': list(
                (
                    await uow.execute(
                        sa.select(RunnerState.state_key).where(RunnerState.workspace_id == workspace_uuid)
                    )
                ).scalars()
            ),
            'quota': [
                (await uow.execute(sa.select(WorkspaceMessageUsageDaily.message_count))).scalar_one(),
            ],
        }


@pytest.mark.contract('multi_instance_isolation')
async def test_two_persistence_instances_keep_tenants_isolated_and_visible_after_commit(manager_pair):
    manager_a, manager_b = manager_pair
    await asyncio.gather(
        _seed_workspace(manager_a, WORKSPACE_A, 'tenant-a'),
        _seed_workspace(manager_a, WORKSPACE_B, 'tenant-b'),
    )

    assert (await _tenant_snapshot(manager_b, WORKSPACE_A)) == {
        'metadata': ['theme'],
        'bots': ['tenant-a-bot'],
        'pipelines': ['tenant-a-pipeline'],
        'knowledge': ['tenant-a-knowledge-base'],
        'documents': ['tenant-a-document'],
        'sessions': ['shared-session'],
        'messages': ['tenant-a-message'],
        'plugins': ['isolation'],
        'api_keys': ['shared-key'],
        'agent_runs': ['tenant-a-run'],
        'run_events': ['tenant-a-run'],
        'event_log': ['tenant-a-event'],
        'transcripts': ['tenant-a-transcript'],
        'persistent_state': ['persistent_state.value'],
        'quota': [1],
    }
    snapshot_b = await _tenant_snapshot(manager_b, WORKSPACE_B)
    assert snapshot_b['bots'] == ['tenant-b-bot']
    assert snapshot_b['messages'] == ['tenant-b-message']
    assert snapshot_b['agent_runs'] == ['tenant-b-run']
    assert snapshot_b['run_events'] == ['tenant-b-run']
    assert snapshot_b['event_log'] == ['tenant-b-event']
    assert snapshot_b['transcripts'] == ['tenant-b-transcript']
    assert snapshot_b['persistent_state'] == ['persistent_state.value']

    async with manager_a.tenant_uow(WORKSPACE_A) as uow:
        await uow.execute(sa.update(Bot).where(Bot.name == 'shared-bot').values(description='updated-a'))
        await uow.execute(sa.delete(KnowledgeBase).where(KnowledgeBase.name == 'shared-knowledge-base'))
    async with manager_b.tenant_uow(WORKSPACE_B) as uow:
        assert (await uow.execute(sa.select(Bot.description))).scalars().all() == ['tenant-b']
        assert (await uow.execute(sa.select(KnowledgeBase.uuid))).scalars().all() == ['tenant-b-knowledge-base']
    async with manager_b.tenant_uow(WORKSPACE_A) as uow:
        assert (await uow.execute(sa.select(Bot.description))).scalars().all() == ['updated-a']
        assert (await uow.execute(sa.select(KnowledgeBase.uuid))).scalars().all() == []


@pytest.mark.contract('multi_instance_concurrency')
async def test_two_persistence_instances_commit_parallel_state_updates_without_deadlock(manager_pair):
    manager_a, manager_b = manager_pair
    await _seed_workspace(manager_a, WORKSPACE_A, 'tenant-a')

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

    async def update_state(manager: PersistenceManager, key: str, value: str) -> None:
        async with manager.tenant_uow(WORKSPACE_A) as uow:
            statement = pg_insert(RunnerState).values(
                runner_id='runner:test',
                binding_identity='tenant-a:binding',
                scope='conversation',
                scope_key='tenant-a:shared-session',
                state_key=key,
                value_json=value,
                workspace_id=WORKSPACE_A,
            )
            await uow.execute(
                statement.on_conflict_do_update(
                    index_elements=[RunnerState.scope_key, RunnerState.state_key],
                    set_={'value_json': statement.excluded.value_json},
                )
            )

    await asyncio.wait_for(
        asyncio.gather(
            update_metadata(manager_a, 'parallel-a', 'a'),
            update_metadata(manager_b, 'parallel-b', 'b'),
            update_metadata(manager_a, 'theme', 'winner-a'),
            update_metadata(manager_b, 'theme', 'winner-b'),
            update_state(manager_a, 'parallel_state_a', 'a'),
            update_state(manager_b, 'parallel_state_b', 'b'),
            update_state(manager_a, 'persistent_state.value', 'winner-a'),
            update_state(manager_b, 'persistent_state.value', 'winner-b'),
        ),
        timeout=10,
    )
    async with manager_a.tenant_uow(WORKSPACE_A) as uow:
        values = dict(
            (await uow.execute(sa.select(WorkspaceMetadata.key, WorkspaceMetadata.value))).all()
        )
    assert values['parallel-a'] == 'a'
    assert values['parallel-b'] == 'b'
    assert values['theme'] in {'winner-a', 'winner-b'}
    async with manager_a.tenant_uow(WORKSPACE_A) as uow:
        states = dict((await uow.execute(sa.select(RunnerState.state_key, RunnerState.value_json))).all())
    assert states['parallel_state_a'] == 'a'
    assert states['parallel_state_b'] == 'b'
    assert states['persistent_state.value'] in {'winner-a', 'winner-b'}

    async with manager_b.tenant_uow(WORKSPACE_B) as uow:
        assert (await uow.execute(sa.select(WorkspaceMetadata.key))).scalars().all() == []
