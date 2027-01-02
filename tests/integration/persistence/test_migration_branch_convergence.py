"""Upgrade real historical ORM schemas through both published migration heads.

The fixtures are DDL snapshots, not current metadata stamped as an old version.
Every ancestor migration runs before we seed branch-specific data and merge.
PostgreSQL cases use a unique task-owned schema; no existing tables are dropped.
"""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from langbot_plugin.entities.io.context import PluginExecutionMode

from langbot.pkg.entity import persistence
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.persistence.alembic_runner import (
    get_alembic_current,
    get_alembic_head,
    run_alembic_downgrade,
    run_alembic_upgrade,
)
from langbot.pkg.plugin.certification import execution_mode_for_persisted_installation
from langbot.pkg.utils import importutil


pytestmark = pytest.mark.integration
importutil.import_modules_in_pkg(persistence)

FIXTURES = Path(__file__).with_name('fixtures')
WORKSPACE = '41100000-0000-4000-8000-000000000001'
ACCOUNT = '41100000-0000-4000-8000-000000000002'
NOW = datetime.datetime(2026, 9, 1)


def _create_bootstrap_tables(connection):
    # Match PersistenceManager.create_tables: 0010/0023 rewrite the session PK,
    # so only 0040 may create the dependent receipt table after those migrations.
    Base.metadata.create_all(
        connection,
        tables=[table for table in Base.metadata.sorted_tables if table.name != 'monitoring_session_receipts'],
    )


@pytest.fixture(params=['sqlite', pytest.param('postgresql', marks=[pytest.mark.slow, pytest.mark.postgres])])
async def convergence_engine(request, tmp_path):
    if request.param == 'sqlite':
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "convergence.db"}')
        try:
            yield engine
        finally:
            await engine.dispose()
        return

    url = os.environ.get('TEST_POSTGRES_URL')
    if not url:
        pytest.skip('TEST_POSTGRES_URL not set')
    schema = f'lb_convergence_{uuid.uuid4().hex}'
    admin = create_async_engine(url)
    engine = create_async_engine(url, connect_args={'server_settings': {'search_path': f'{schema},public'}})
    try:
        async with admin.begin() as conn:
            await conn.exec_driver_sql(f'CREATE SCHEMA {schema}')
        yield engine
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS {schema} CASCADE')
        await admin.dispose()


async def _insert(conn, table_name, **values):
    table = await conn.run_sync(lambda sync: sa.Table(table_name, sa.MetaData(), autoload_with=sync))
    # Historical baseline tables predate Workspace identity and event bindings.
    await conn.execute(table.insert().values(**{key: value for key, value in values.items() if key in table.c}))


async def _seed_common(engine):
    async with engine.begin() as conn:
        tables = await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
        await _insert(conn, 'metadata', key='instance_uuid', value='migration-convergence')
        await _insert(
            conn, 'users', uuid=ACCOUNT, user='owner@example.com', normalized_email='owner@example.com', password='hash'
        )
        if 'workspaces' in tables:
            await _insert(
                conn,
                'workspaces',
                uuid=WORKSPACE,
                instance_uuid='migration-convergence',
                name='Fixture',
                slug='fixture',
                created_by_account_uuid=ACCOUNT,
            )
            await _insert(
                conn,
                'workspace_memberships',
                uuid='41100000-0000-4000-8000-000000000003',
                workspace_uuid=WORKSPACE,
                account_uuid=ACCOUNT,
                role='owner',
                source='local',
            )
        await _insert(
            conn,
            'model_providers',
            uuid='provider-1',
            workspace_uuid=WORKSPACE,
            name='Fixture provider',
            requester='openai',
            base_url='https://fixture.invalid',
            api_keys=['fixture-key'],
        )
        await _insert(
            conn,
            'llm_models',
            uuid='model-1',
            workspace_uuid=WORKSPACE,
            name='Fixture model',
            provider_uuid='provider-1',
            abilities=['vision'],
            extra_args={'sentinel': 'preserve-model'},
            prefered_ranking=7,
            reasoning_config={'level': 'provider_default'},
        )
        await _insert(
            conn,
            'legacy_pipelines',
            uuid='pipeline-1',
            workspace_uuid=WORKSPACE,
            name='Fixture pipeline',
            description='preserve pipeline',
            for_version='4',
            is_default=True,
            stages=[],
            config={},
            extensions_preferences={},
        )
        await _insert(
            conn,
            'bots',
            uuid='bot-1',
            workspace_uuid=WORKSPACE,
            name='Fixture bot',
            description='preserve bot',
            adapter='fixture',
            adapter_config={},
            enable=False,
            use_pipeline_uuid='pipeline-1',
            event_bindings=[
                {
                    'id': 'route-1',
                    'event_pattern': 'message.*',
                    'target_type': 'pipeline',
                    'target_uuid': 'pipeline-1',
                    'enabled': True,
                }
            ],
            plugin_processors=[{'processor_uuid': 'agent-1', 'enabled': True}],
        )
        for index, bot in enumerate(('bot-1', 'bot-2')):
            await _insert(
                conn,
                'monitoring_messages',
                id=f'message-{index}',
                workspace_uuid=WORKSPACE,
                timestamp=NOW,
                bot_id=bot,
                bot_name=bot,
                pipeline_id='pipeline-1',
                pipeline_name='Fixture pipeline',
                message_content=f'preserve message {index}',
                session_id='shared-session',
                status='success',
                level='info',
                role='user',
            )
        await _insert(
            conn,
            'monitoring_sessions',
            workspace_uuid=WORKSPACE,
            session_id='shared-session',
            bot_id='bot-1',
            bot_name='bot-1',
            pipeline_id='pipeline-1',
            pipeline_name='Fixture pipeline',
            message_count=1,
            start_time=NOW,
            last_activity=NOW,
            is_active=True,
        )


async def _seed_branch_data(engine, source):
    async with engine.begin() as conn:
        if source == 'master':
            await _insert(
                conn,
                'passkey_credentials',
                uuid='41100000-0000-4000-8000-000000000004',
                account_uuid=ACCOUNT,
                name='Fixture passkey',
                credential_id='fixture-credential',
                public_key='fixture-public-key',
                sign_count=7,
                backed_up=True,
            )
            await _insert(
                conn,
                'codex_credentials',
                provider_uuid='provider-1',
                workspace_uuid=WORKSPACE,
                payload={'fixture': 'preserve-codex'},
                version=3,
                lease_until=0.0,
            )
            # Master already supports colliding bot sessions before this merge.
            await _insert(
                conn,
                'monitoring_sessions',
                workspace_uuid=WORKSPACE,
                session_id='shared-session',
                bot_id='bot-2',
                bot_name='bot-2',
                pipeline_id='pipeline-1',
                pipeline_name='Fixture pipeline',
                message_count=1,
                start_time=NOW,
                last_activity=NOW,
                is_active=True,
            )
        if source == 'beta':
            await _insert(
                conn,
                'agents',
                uuid='agent-1',
                workspace_uuid=WORKSPACE,
                name='Fixture agent',
                description='preserve agent',
                kind='event_processor',
                component_ref='fixture:Runner',
                config={'fixture': 'preserve-agent'},
                supported_event_patterns=['message.*'],
            )
            await _insert(
                conn,
                'runner_state',
                runner_id='fixture:Runner',
                binding_identity='agent-1',
                scope='bot',
                scope_key='fixture-scope',
                state_key='fixture-state',
                value_json='{"sentinel": 411}',
                bot_id='bot-1',
                workspace_id=WORKSPACE,
                created_at=NOW,
                updated_at=NOW,
            )


async def _assert_merged_schema_and_data(engine, source):
    assert await get_alembic_current(engine) == get_alembic_head()
    async with engine.connect() as conn:
        inspector_data = await conn.run_sync(
            lambda sync: {
                'tables': set(sa.inspect(sync).get_table_names()),
                'bot_columns': {c['name'] for c in sa.inspect(sync).get_columns('bots')},
                'agent_columns': {c['name'] for c in sa.inspect(sync).get_columns('agents')},
                'session_pk': sa.inspect(sync).get_pk_constraint('monitoring_sessions')['constrained_columns'],
            }
        )
        assert {'agents', 'runner_state', 'codex_credentials', 'passkey_credentials'} <= inspector_data['tables']
        assert {'event_bindings', 'plugin_processors'} <= inspector_data['bot_columns']
        assert 'enabled' not in inspector_data['agent_columns']
        assert inspector_data['session_pk'] == ['workspace_uuid', 'bot_id', 'session_id']
        assert await conn.scalar(sa.text('SELECT password FROM users')) == 'hash'
        assert await conn.scalar(sa.text('SELECT COUNT(*) FROM workspace_memberships')) == 1
        assert await conn.scalar(sa.text('SELECT name FROM model_providers')) == 'Fixture provider'
        models = await conn.run_sync(lambda sync: sa.Table('llm_models', sa.MetaData(), autoload_with=sync))
        assert 'abilities' not in models.c
        model = (
            await conn.execute(
                sa.select(
                    models.c.name,
                    models.c.extra_args,
                    models.c.prefered_ranking,
                    models.c.reasoning_config,
                )
            )
        ).one()
        assert tuple(model) == (
            'Fixture model',
            {'sentinel': 'preserve-model'},
            7,
            {'level': 'provider_default'},
        )
        reasoning_column = await conn.run_sync(
            lambda sync: next(
                column for column in sa.inspect(sync).get_columns('llm_models') if column['name'] == 'reasoning_config'
            )
        )
        assert reasoning_column['nullable'] is False
        assert await conn.scalar(sa.text('SELECT description FROM legacy_pipelines')) == 'preserve pipeline'
        assert (
            await conn.execute(sa.text('SELECT message_content FROM monitoring_messages ORDER BY id'))
        ).scalars().all() == [
            'preserve message 0',
            'preserve message 1',
        ]
        assert (
            await conn.execute(sa.text('SELECT bot_id FROM monitoring_sessions ORDER BY bot_id'))
        ).scalars().all() == [
            'bot-1',
            'bot-2',
        ]
        bots = await conn.run_sync(lambda sync: sa.Table('bots', sa.MetaData(), autoload_with=sync))
        row = (await conn.execute(sa.select(bots.c.event_bindings, bots.c.plugin_processors))).one()
        assert row.event_bindings[0]['target_uuid'] == 'pipeline-1'
        if source == 'beta':
            assert row.plugin_processors == [{'processor_uuid': 'agent-1', 'enabled': True}]
            assert await conn.scalar(sa.text('SELECT value_json FROM runner_state')) == '{"sentinel": 411}'
            assert await conn.scalar(sa.text('SELECT name FROM agents')) == 'Fixture agent'
        if source == 'master':
            assert await conn.scalar(sa.text('SELECT sign_count FROM passkey_credentials')) == 7
            credentials = await conn.run_sync(
                lambda sync: sa.Table('codex_credentials', sa.MetaData(), autoload_with=sync)
            )
            assert await conn.scalar(sa.select(credentials.c.payload)) == {'fixture': 'preserve-codex'}
        if engine.dialect.name == 'postgresql':
            rows = (
                await conn.execute(
                    sa.text(
                        'SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, '
                        'EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid '
                        "AND p.polname = 'langbot_workspace_isolation') AS policy "
                        'FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace '
                        "WHERE n.nspname = current_schema() AND c.relname IN ('agents', 'codex_credentials', 'monitoring_sessions')"
                    )
                )
            ).all()
            assert len(rows) == 3
            assert all(row.relrowsecurity and row.relforcerowsecurity and row.policy for row in rows)
        else:
            assert (await conn.exec_driver_sql('PRAGMA foreign_key_check')).all() == []


async def _load_historical_schema(engine, source):
    fixture = json.loads((FIXTURES / f'{source}_schema.json').read_text())
    async with engine.begin() as conn:
        for statement in fixture['dialects'][engine.dialect.name]:
            await conn.exec_driver_sql(statement)
    # Execute the published ancestors; never stamp an empty or current schema.
    await run_alembic_upgrade(engine, fixture['revision'])
    assert await get_alembic_current(engine) == fixture['revision']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('source', 'checkpoint'),
    [
        ('baseline', None),
        ('baseline', '0016_space_launch_replay'),
        ('baseline', '0018_merge_workspace_heads'),
        ('baseline', '0018_llm_reasoning_config'),
        ('master', None),
        ('beta', None),
    ],
)
@pytest.mark.contract('migration_history')
async def test_historical_schema_and_populated_branch_upgrade(convergence_engine, source, checkpoint):
    engine = convergence_engine
    await _load_historical_schema(engine, source)
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
        if source == 'master':
            assert {'codex_credentials', 'passkey_credentials'} <= tables
            assert 'agents' not in tables and 'runner_state' not in tables
        elif source == 'beta':
            assert {'agents', 'runner_state'} <= tables
            assert 'codex_credentials' not in tables and 'passkey_credentials' not in tables
            assert await conn.run_sync(
                lambda sync: sa.inspect(sync).get_pk_constraint('monitoring_sessions')['constrained_columns']
            ) == ['workspace_uuid', 'session_id']
        else:
            assert 'workspaces' not in tables
    await _seed_common(engine)
    await _seed_branch_data(engine, source)
    if source == 'baseline' and engine.dialect.name == 'postgresql':
        # Match PersistenceManager's staged legacy bootstrap: expand the
        # account/resource contract before creating deferred tenant tables.
        # RLS 0011 requires those tables (including monitoring_tool_calls).
        await run_alembic_upgrade(engine, '0010_scope_resources')
        async with engine.begin() as conn:
            await conn.run_sync(_create_bootstrap_tables)
    if checkpoint is not None:
        await run_alembic_upgrade(engine, checkpoint)
        assert await get_alembic_current(engine) == checkpoint
    await run_alembic_upgrade(engine, 'head')
    await _assert_merged_schema_and_data(engine, source)
    await run_alembic_upgrade(engine, 'head')
    await _assert_merged_schema_and_data(engine, source)


@pytest.mark.asyncio
@pytest.mark.contract('migration_fresh_schema')
async def test_empty_database_startup_schema_then_real_migrations(convergence_engine):
    engine = convergence_engine
    async with engine.begin() as conn:
        assert await conn.run_sync(lambda sync: sa.inspect(sync).get_table_names()) == []
        # Startup bootstraps compatible tables before Alembic creates dependent tables.
        await conn.run_sync(_create_bootstrap_tables)
        assert not await conn.run_sync(lambda sync: sa.inspect(sync).has_table('monitoring_session_receipts'))
        await conn.execute(
            Base.metadata.tables['metadata'].insert().values(key='instance_uuid', value='migration-convergence-fresh')
        )
        await conn.execute(
            Base.metadata.tables['users']
            .insert()
            .values(
                uuid=ACCOUNT, user='fresh@example.com', normalized_email='fresh@example.com', password='fresh-password'
            )
        )
    await run_alembic_upgrade(engine, 'head')
    assert await get_alembic_current(engine) == get_alembic_head()
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
        assert {
            'users',
            'bots',
            'agents',
            'runner_state',
            'directory_projection_inbox',
            'passkey_credentials',
            'monitoring_session_receipts',
        } <= tables
        assert await conn.scalar(sa.text('SELECT password FROM users')) == 'fresh-password'
        assert await conn.run_sync(
            lambda sync: sa.inspect(sync).get_pk_constraint('monitoring_sessions')['constrained_columns']
        ) == ['workspace_uuid', 'bot_id', 'session_id']
        receipt_keys = await conn.run_sync(
            lambda sync: sa.inspect(sync).get_foreign_keys('monitoring_session_receipts')
        )
        assert any(
            key['referred_table'] == 'monitoring_sessions'
            and key['constrained_columns'] == key['referred_columns'] == ['workspace_uuid', 'bot_id', 'session_id']
            and key['options']['ondelete'] == 'CASCADE'
            for key in receipt_keys
        )
        if engine.dialect.name == 'sqlite':
            assert (await conn.exec_driver_sql('PRAGMA foreign_key_check')).all() == []

    await run_alembic_upgrade(engine, 'head')
    assert await get_alembic_current(engine) == get_alembic_head()


@pytest.mark.asyncio
@pytest.mark.contract('migration_history')
async def test_operation_log_unknown_preserves_history_and_refuses_lossy_downgrade(convergence_engine):
    engine = convergence_engine
    previous, current = '0070_backfill_plugin_inbound', '0071_operation_log_unknown'
    table = 'workspace_operation_logs'
    fixture = json.loads((FIXTURES / 'master_schema.json').read_text())
    async with engine.begin() as conn:
        for statement in fixture['dialects'][engine.dialect.name]:
            await conn.exec_driver_sql(statement)
    await run_alembic_upgrade(engine, fixture['revision'])
    await _seed_common(engine)
    await run_alembic_upgrade(engine, previous)

    async def insert(outcome, **values):
        async with engine.begin() as conn:
            await _insert(conn, table, workspace_uuid=WORKSPACE, outcome=outcome, **values)

    async def history():
        async with engine.connect() as conn:
            return (
                await conn.execute(
                    sa.text('SELECT id, outcome, record_hash, prev_hash FROM workspace_operation_logs ORDER BY id')
                )
            ).all()

    async def check_schema():
        async with engine.connect() as conn:
            indexes = await conn.run_sync(lambda c: sa.inspect(c).get_indexes(table))
            assert {index['name'] for index in indexes} == {i.name for i in Base.metadata.tables[table].indexes}
            fks = await conn.run_sync(lambda c: sa.inspect(c).get_foreign_keys(table))
            assert any(
                fk['referred_table'] == 'workspaces' and fk['options'].get('ondelete') == 'CASCADE' for fk in fks
            )
            if engine.dialect.name == 'postgresql':
                row = (
                    await conn.execute(
                        sa.text(
                            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = 'workspace_operation_logs'::regclass"
                        )
                    )
                ).one()
                assert row == (True, True)

    await insert('ok', record_hash='a' * 64)
    await insert('denied', prev_hash='a' * 64, record_hash='b' * 64)
    await insert('error', prev_hash='b' * 64, record_hash='c' * 64)
    before = await history()
    with pytest.raises(sa.exc.IntegrityError, match='ck_workspace_operation_logs_outcome'):
        await insert('unknown')
    await run_alembic_upgrade(engine, current)
    await check_schema()
    assert await history() == before
    with pytest.raises(sa.exc.IntegrityError, match='ck_workspace_operation_logs_outcome'):
        await insert('invalid')
    with pytest.raises(sa.exc.IntegrityError, match='ck_workspace_operation_logs_level'):
        await insert('ok', level=3)

    await run_alembic_downgrade(engine, previous)
    await check_schema()
    assert await history() == before
    with pytest.raises(sa.exc.IntegrityError, match='ck_workspace_operation_logs_outcome'):
        await insert('unknown')
    await run_alembic_upgrade(engine, current)
    await insert('unknown', prev_hash='c' * 64, record_hash='d' * 64)
    with pytest.raises(RuntimeError, match='unknown outcomes'):
        await run_alembic_downgrade(engine, previous)
    assert await get_alembic_current(engine) == current
    rows = await history()
    assert rows[:-1] == before
    assert rows[-1][1:] == ('unknown', 'd' * 64, 'c' * 64)


def _legacy_shared_certification(**overrides):
    certification = {
        'normalized_digest': 'B' * 64,
        'verification': 'valid',
        'certificate_runtime_profile': 'shared-runtime-v1',
        'certificate_id': 'ed25519:trusted-issuer',
        'runtime_profile': 'shared-runtime-v1',
        'admission_code': 'CERTIFIED_PLUGIN_SHARED_ELIGIBLE',
        'preserved_certificate_key': {'nested': True},
    }
    certification.update(overrides)
    return certification


@pytest.mark.asyncio
async def test_certification_artifact_digest_backfill_is_safe_and_keeps_legacy_dedicated(convergence_engine):
    engine = convergence_engine
    async with engine.begin() as conn:
        await conn.run_sync(_create_bootstrap_tables)
    await run_alembic_upgrade(engine, '0031_merge_totp_assistant')

    valid_digest = 'a' * 64
    rows = {
        'eligible-a': (_legacy_shared_certification(), valid_digest),
        'eligible-b': (_legacy_shared_certification(), valid_digest),
        'present-matching': (_legacy_shared_certification(artifact_digest=valid_digest), valid_digest),
        'present-mismatched': (_legacy_shared_certification(artifact_digest='c' * 64), valid_digest),
        'invalid': (_legacy_shared_certification(verification='invalid'), valid_digest),
        'incomplete': (_legacy_shared_certification(certificate_id='   '), valid_digest),
        'missing-fact': (
            {
                key: value
                for key, value in _legacy_shared_certification().items()
                if key != 'certificate_runtime_profile'
            },
            valid_digest,
        ),
        'malformed-normalized': (_legacy_shared_certification(normalized_digest='g' * 64), valid_digest),
        'dedicated-certificate': (
            _legacy_shared_certification(certificate_runtime_profile='dedicated'),
            valid_digest,
        ),
        'dedicated': (_legacy_shared_certification(runtime_profile='dedicated'), valid_digest),
        'wrong-admission': (_legacy_shared_certification(admission_code='SHARED_ELIGIBLE'), valid_digest),
        'uppercase-row-digest': (_legacy_shared_certification(), 'A' * 64),
        'nonhex-row-digest': (_legacy_shared_certification(), 'g' * 64),
    }
    plugin_settings = Base.metadata.tables['plugin_settings']
    workspaces = Base.metadata.tables['workspaces']
    async with engine.begin() as conn:
        for index, (name, (certification, artifact_digest)) in enumerate(rows.items(), start=1):
            workspace_uuid = f'41100000-0000-4000-8000-{index:012d}'
            await conn.execute(
                workspaces.insert().values(
                    uuid=workspace_uuid,
                    instance_uuid=f'cert-backfill-{index}',
                    name=name,
                    slug=name,
                )
            )
            await conn.execute(
                plugin_settings.insert().values(
                    workspace_uuid=workspace_uuid,
                    plugin_author='langbot',
                    plugin_name=name,
                    installation_uuid=f'51100000-0000-4000-8000-{index:012d}',
                    artifact_digest=artifact_digest,
                    runtime_revision=1,
                    install_info={
                        '_certification': certification,
                        'preserved_install_key': ['keep', {'nested': True}],
                    },
                )
            )

    await run_alembic_upgrade(engine, 'head')
    # Re-running the data revision itself must also be harmless.
    migration = __import__(
        'langbot.pkg.persistence.alembic.versions.0032_certification_artifact_digest_backfill',
        fromlist=['upgrade'],
    )
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: migration.backfill_certification_artifact_digests(sync))
        stored = {
            name: (artifact_digest, install_info)
            for name, artifact_digest, install_info in (
                await conn.execute(
                    sa.select(
                        plugin_settings.c.plugin_name,
                        plugin_settings.c.artifact_digest,
                        plugin_settings.c.install_info,
                    )
                )
            ).all()
        }

    for name in ('eligible-a', 'eligible-b'):
        eligible_digest, eligible_info = stored[name]
        assert eligible_info['preserved_install_key'] == ['keep', {'nested': True}]
        assert eligible_info['_certification']['preserved_certificate_key'] == {'nested': True}
        assert eligible_info['_certification']['artifact_digest'] == eligible_digest == valid_digest
        assert (
            execution_mode_for_persisted_installation(
                artifact_digest=eligible_digest,
                install_info=eligible_info,
            )
            is PluginExecutionMode.DEDICATED
        )

    for name, (original_certification, artifact_digest) in rows.items():
        if name in {'eligible-a', 'eligible-b'}:
            continue
        stored_digest, stored_info = stored[name]
        assert stored_digest == artifact_digest
        assert stored_info['_certification'] == original_certification
        if name != 'present-matching':
            assert (
                execution_mode_for_persisted_installation(
                    artifact_digest=stored_digest,
                    install_info=stored_info,
                )
                is PluginExecutionMode.DEDICATED
            )


@pytest.mark.asyncio
async def test_merge_only_downgrade_preserves_both_branch_schemas(convergence_engine):
    engine = convergence_engine
    async with engine.begin() as conn:
        await conn.run_sync(_create_bootstrap_tables)
    await run_alembic_upgrade(engine, 'head')
    await _seed_common(engine)
    await _seed_branch_data(engine, 'master')
    await _seed_branch_data(engine, 'beta')
    # Targeting a parent removes only the merge, leaving both parent heads.
    # A relative -1 is ambiguous at a merge point. Neither feature is reverted.
    await run_alembic_downgrade(engine, '0024_passkey_credentials')
    async with engine.connect() as conn:
        revisions = set((await conn.execute(sa.text('SELECT version_num FROM alembic_version'))).scalars())
        knowledge_columns = await conn.run_sync(
            lambda sync: {column['name'] for column in sa.inspect(sync).get_columns('knowledge_bases')}
        )
    assert revisions == {'0024_passkey_credentials', '0026_knowledge_base_drafts'}
    assert 'initialized' in knowledge_columns
    await run_alembic_upgrade(engine, 'head')
    await _assert_merged_schema_and_data(engine, 'master')
    await _assert_merged_schema_and_data(engine, 'beta')


@pytest.mark.asyncio
async def test_model_flags_roundtrip_preserves_workspace_settings(convergence_engine):
    engine = convergence_engine
    from langbot.pkg.persistence.alembic_runner import run_alembic_stamp

    metadata = sa.MetaData()
    table = sa.Table(
        'llm_models',
        metadata,
        sa.Column('uuid', sa.String, primary_key=True),
        sa.Column('workspace_uuid', sa.String, nullable=False),
        sa.Column('provider_uuid', sa.String, nullable=False),
        sa.Column('name', sa.String, nullable=False),
        sa.Column('abilities', sa.JSON, nullable=False),
        sa.Column('reasoning_config', sa.JSON, nullable=False),
        sa.Column('extra_args', sa.JSON, nullable=False),
        sa.Column('context_length', sa.Integer),
        sa.Column('prefered_ranking', sa.Integer),
    )
    rows = [
        dict(
            uuid=f'm{i}',
            workspace_uuid=f'workspace-{i % 2}',
            provider_uuid=f'provider-{i % 2}',
            name=f'model-{i}',
            abilities=flags,
            reasoning_config={'level': 'high'},
            extra_args={'temperature': 0.3},
            context_length=32000,
            prefered_ranking=i,
        )
        for i, flags in enumerate([[], ['vision'], ['vision', 'func_call'], ['reasoning', 'pdf_input', 'legacy']])
    ]
    runner = 'plugin:langbot-team/LocalAgent/default'
    agents = Base.metadata.tables['agents']
    pipelines = Base.metadata.tables['legacy_pipelines']
    defaults = Base.metadata.tables['workspace_metadata']
    workspaces = Base.metadata.tables['workspaces']

    async def bindings(conn):
        return [
            (await conn.execute(sa.select(source).order_by(source.c.workspace_uuid))).mappings().all()
            for source in (agents, pipelines, defaults)
        ]

    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
        await conn.run_sync(
            lambda sync: Base.metadata.create_all(
                sync, tables=[Base.metadata.tables['users'], workspaces, agents, pipelines, defaults]
            )
        )
        await conn.execute(table.insert(), rows)
        for i in range(2):
            workspace = f'workspace-{i}'
            primary, backup = f'm{i}', f'm{i + 2}'
            await conn.execute(
                workspaces.insert().values(
                    uuid=workspace, instance_uuid='instance', name=workspace, slug=workspace, source='cloud_projection'
                )
            )
            await conn.execute(
                defaults.insert().values(workspace_uuid=workspace, key='starred_llm_model', value=backup)
            )
            for source, first, second in ((agents, backup, primary), (pipelines, primary, backup)):
                config = {
                    'runner': {'id': runner},
                    'runner_config': {
                        runner: {'model': {'primary': first, 'fallbacks': [second], 'reasoning': {backup: 'high'}}}
                    },
                }
                values = dict(workspace_uuid=workspace, uuid=f'{source.name}-{i}', name=workspace, config=config)
                if source is pipelines:
                    values.update(
                        config={'ai': config}, description='', stages=[], for_version='4.12.4', is_default=True
                    )
                await conn.execute(source.insert().values(**values))
        original = await bindings(conn)
        assert [len(group) for group in original] == [2, 2, 2]
    await run_alembic_stamp(engine, '0081_editor_revisions')
    for target in (
        '0082_drop_model_abilities',
        '0082_drop_model_abilities',
        '0081_editor_revisions',
        '0082_drop_model_abilities',
    ):
        rollback = target == '0081_editor_revisions'
        await (run_alembic_downgrade if rollback else run_alembic_upgrade)(engine, target)
        async with engine.connect() as conn:
            current = await conn.run_sync(lambda sync: sa.Table('llm_models', sa.MetaData(), autoload_with=sync))
            assert ('abilities' in current.c) == rollback
            actual = (await conn.execute(sa.select(current).order_by(current.c.uuid))).mappings().all()
            expected = [{k: v for k, v in row.items() if k != 'abilities'} for row in rows]
            if rollback:
                expected = [dict(row, abilities=[]) for row in expected]
            assert actual == expected
            assert await bindings(conn) == original


@pytest.mark.asyncio
@pytest.mark.contract('migration_history')
async def test_runtime_and_model_branches_restore_each_pre_merge_release(convergence_engine):
    engine = convergence_engine
    await _load_historical_schema(engine, 'master')
    await _seed_common(engine)
    await _seed_branch_data(engine, 'master')
    await run_alembic_upgrade(engine, '0082_runtime_pairing')
    keys = Base.metadata.tables['api_keys']
    devices = Base.metadata.tables['execution_runtimes']
    slot = dict(workspace_uuid=WORKSPACE, runtime_id='desk', name='Desk')
    async with engine.begin() as conn:
        await conn.execute(devices.insert().values(**slot, owner_uuid=ACCOUNT, paired=True, shared=False))
        await conn.execute(keys.insert().values(**slot, key_hash='fixture', scopes=['runtime.operate']))
    await run_alembic_upgrade(engine)
    await _assert_merged_schema_and_data(engine, 'master')

    # Targeting a parent directly leaves both parents as heads. Name the branch to remove.
    remove_runtime = '0082_runtime_pairing@0081_editor_revisions'
    for target in ('0081_editor_revisions', remove_runtime):
        with pytest.raises(RuntimeError, match='Revoke paired runtime credentials'):
            await run_alembic_downgrade(engine, target)
        # Even if the model downgrade ran first, the guard must leave the single head intact.
        await _assert_merged_schema_and_data(engine, 'master')
        async with engine.connect() as conn:
            assert await conn.scalar(sa.select(devices.c.owner_uuid)) == ACCOUNT
            assert (await conn.execute(sa.select(keys.c.runtime_id, keys.c.status))).one() == ('desk', 'active')

    await run_alembic_downgrade(engine, '0082_drop_model_abilities@0081_editor_revisions')
    # Removing the model branch keeps the Workflow revision above runtime pairing.
    assert await get_alembic_current(engine) == '0083_workflow_delegation'
    async with engine.connect() as conn:
        columns = await conn.run_sync(lambda sync: sa.inspect(sync).get_columns('workflow_executions'))
        assert 'continuation' in {column['name'] for column in columns}
        assert await conn.scalar(sa.select(devices.c.owner_uuid)) == ACCOUNT
    await run_alembic_downgrade(engine, '0082_runtime_pairing')
    assert await get_alembic_current(engine) == '0082_runtime_pairing'
    async with engine.connect() as conn:
        assert await conn.scalar(sa.text('SELECT count(abilities) FROM llm_models')) == 1
        assert await conn.scalar(sa.select(devices.c.owner_uuid)) == ACCOUNT
    await run_alembic_upgrade(engine)
    async with engine.begin() as conn:
        await conn.execute(keys.update().where(keys.c.runtime_id == 'desk').values(status='revoked'))
    await run_alembic_downgrade(engine, remove_runtime)
    assert await get_alembic_current(engine) == '0082_drop_model_abilities'
    async with engine.connect() as conn:
        assert not await conn.run_sync(lambda sync: sa.inspect(sync).has_table('execution_runtimes'))
        assert 'runtime_id' not in await conn.run_sync(
            lambda sync: {c['name'] for c in sa.inspect(sync).get_columns('api_keys')}
        )
        assert await conn.scalar(sa.select(keys.c.status)) == 'revoked'
    await run_alembic_upgrade(engine)
    await _assert_merged_schema_and_data(engine, 'master')
    async with engine.connect() as conn:
        assert (await conn.execute(sa.select(keys.c.runtime_id, keys.c.status))).one() == (None, 'revoked')
        assert await conn.scalar(sa.select(sa.func.count()).select_from(devices)) == 0
