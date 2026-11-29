"""Shared populated-database migration assertions for SQLite and PostgreSQL."""

from __future__ import annotations

import datetime
import copy
import json
from pathlib import Path

import sqlalchemy as sa

from langbot.pkg.entity import persistence
from langbot.pkg.persistence.alembic_runner import (
    get_alembic_current,
    get_alembic_head,
    run_alembic_downgrade,
    run_alembic_upgrade,
)
from langbot.pkg.utils import importutil


importutil.import_modules_in_pkg(persistence)

FIXTURES = Path(__file__).with_name('fixtures')
HISTORICAL_REVISION = '0025_bot_plugin_processors'
ROLLBACK_REVISION = '0058_platform_command_sync'
WORKSPACE = '16680000-0000-4000-8000-000000000001'
ACCOUNT = '16680000-0000-4000-8000-000000000002'
MEMBERSHIP = '16680000-0000-4000-8000-000000000003'
BOT = 'bot-populated'
PIPELINE = 'pipeline-populated'
KNOWLEDGE_BASE = 'kb-populated'
DOCUMENT = 'document-populated'
CHUNK = 'chunk-populated'
RUN = 'run-populated'

TABLE_KEYS = {
    'users': ('uuid', ACCOUNT),
    'workspaces': ('uuid', WORKSPACE),
    'workspace_memberships': ('uuid', MEMBERSHIP),
    'legacy_pipelines': ('uuid', PIPELINE),
    'bots': ('uuid', BOT),
    'plugin_settings': ('plugin_name', 'fixture-plugin'),
    'binary_storages': ('unique_key', 'plugin-state'),
    'knowledge_bases': ('uuid', KNOWLEDGE_BASE),
    'knowledge_base_files': ('uuid', DOCUMENT),
    'knowledge_base_chunks': ('uuid', CHUNK),
    'agent_run': ('run_id', RUN),
    'agent_run_event': ('run_id', RUN),
}

REQUIRED_TABLES = tuple(TABLE_KEYS)

# These columns are deliberately transformed by later migrations. Every other
# column present in the historical row must remain byte-for-byte equivalent.
TRANSFORMED_COLUMNS = {
    'legacy_pipelines': {'config', 'stages'},
    'bots': {'event_bindings'},
    'plugin_settings': {'config'},
}

LEGACY_POLICY = {
    'trigger': {
        'group-respond-rules': {'enabled': True, 'at': True, 'prefix': ['!'], 'regexp': [], 'random': 0.5},
    },
    'safety': {
        'content-filter': {'scope': 'income-msg', 'check-sensitive-words': True},
    },
}

LEGACY_PERMISSIONS = {
    'workspace_operations': [],
    'capabilities': [
        'bot.message.send',
        'bot.platform_api',
        'bot.read',
        'config.read',
        'knowledge.parser',
        'knowledge.read',
        'knowledge.vector',
        'langbot.info',
        'mcp',
        'models.invoke',
        'models.read',
        'plugin.read',
        'plugin_tools',
        'sandbox',
        'storage.plugin',
        'storage.workspace',
    ],
}


async def _reflect_table(conn, name: str) -> sa.Table:
    return await conn.run_sync(lambda sync: sa.Table(name, sa.MetaData(), autoload_with=sync))


async def _insert(conn, table_name: str, **values) -> None:
    table = await _reflect_table(conn, table_name)
    unknown = set(values) - set(table.c.keys())
    assert not unknown, f'{table_name} seed contains unknown columns: {sorted(unknown)}'
    await conn.execute(table.insert().values(values))


async def _snapshot(conn) -> dict[str, dict[str, object]]:
    snapshot = {}
    for table_name, (key, value) in TABLE_KEYS.items():
        table = await _reflect_table(conn, table_name)
        row = (await conn.execute(sa.select(table).where(table.c[key] == value))).mappings().one()
        snapshot[table_name] = dict(row)
    return snapshot


async def _count_rows(conn) -> dict[str, int]:
    return {
        name: int(await conn.scalar(sa.select(sa.func.count()).select_from(sa.table(name)))) for name in REQUIRED_TABLES
    }


async def _assert_preserved(conn, baseline: dict[str, dict[str, object]]) -> None:
    current = await _snapshot(conn)
    for table_name, expected in baseline.items():
        actual = current[table_name]
        assert set(expected) <= set(actual), f'{table_name} lost historical columns'
        for column, value in expected.items():
            if column not in TRANSFORMED_COLUMNS.get(table_name, set()):
                assert actual[column] == value, f'{table_name}.{column} changed unexpectedly'


async def _assert_relationships(conn) -> None:
    relationships = (
        ('workspace_memberships', 'workspace_uuid', 'workspaces', 'uuid'),
        ('workspace_memberships', 'account_uuid', 'users', 'uuid'),
        ('workspaces', 'created_by_account_uuid', 'users', 'uuid'),
        ('bots', 'workspace_uuid', 'workspaces', 'uuid'),
        ('legacy_pipelines', 'workspace_uuid', 'workspaces', 'uuid'),
        ('plugin_settings', 'workspace_uuid', 'workspaces', 'uuid'),
        ('binary_storages', 'workspace_uuid', 'workspaces', 'uuid'),
        ('knowledge_bases', 'workspace_uuid', 'workspaces', 'uuid'),
        ('knowledge_base_files', 'workspace_uuid', 'workspaces', 'uuid'),
        ('knowledge_base_files', 'kb_id', 'knowledge_bases', 'uuid'),
        ('knowledge_base_chunks', 'workspace_uuid', 'workspaces', 'uuid'),
        ('knowledge_base_chunks', 'file_id', 'knowledge_base_files', 'uuid'),
        ('agent_run', 'workspace_id', 'workspaces', 'uuid'),
        ('agent_run', 'bot_id', 'bots', 'uuid'),
        ('agent_run_event', 'run_id', 'agent_run', 'run_id'),
    )
    for child, child_column, parent, parent_column in relationships:
        missing = await conn.scalar(
            sa.text(
                f'SELECT COUNT(*) FROM "{child}" child '
                f'WHERE child."{child_column}" IS NOT NULL AND NOT EXISTS '
                f'(SELECT 1 FROM "{parent}" parent WHERE parent."{parent_column}" = child."{child_column}")'
            )
        )
        assert missing == 0, f'{child}.{child_column} has broken references'


async def _assert_pg_constraints(conn) -> None:
    if conn.engine.dialect.name != 'postgresql':
        return
    invalid = await conn.scalar(
        sa.text(
            """
            SELECT COUNT(*)
            FROM pg_constraint constraint_row
            JOIN pg_class child_table ON child_table.oid = constraint_row.conrelid
            JOIN pg_namespace table_schema ON table_schema.oid = child_table.relnamespace
            WHERE constraint_row.contype = 'f'
              AND NOT constraint_row.convalidated
              AND table_schema.nspname = current_schema()
              AND child_table.relname = ANY(:table_names)
            """
        ),
        {'table_names': list(REQUIRED_TABLES)},
    )
    assert invalid == 0, 'populated migration left an unvalidated foreign key'


async def _assert_schema_contract(conn) -> None:
    columns = {}
    for table_name in REQUIRED_TABLES:
        columns[table_name] = {
            column['name'] for column in await conn.run_sync(lambda sync, t=table_name: sa.inspect(sync).get_columns(t))
        }
    required_columns = {
        'knowledge_bases': {'initialized', 'deleting'},
        'knowledge_base_files': {'engine_document_id', 'artifact_id'},
        'plugin_settings': {'permission_declaration', 'permission_grants', 'permission_snapshot'},
        'bots': {'command_settings', 'platform_command_sync', 'message_policy'},
        'legacy_pipelines': {'message_policy_backup'},
    }
    for table_name, names in required_columns.items():
        assert names <= columns[table_name], f'{table_name} is missing migrated columns'

    table = await _reflect_table(conn, 'knowledge_bases')
    assert await conn.scalar(sa.select(table.c.initialized).where(table.c.uuid == KNOWLEDGE_BASE)) is True
    assert await conn.scalar(sa.select(table.c.deleting).where(table.c.uuid == KNOWLEDGE_BASE)) is False

    table = await _reflect_table(conn, 'knowledge_base_files')
    row = (await conn.execute(sa.select(table).where(table.c.uuid == DOCUMENT))).mappings().one()
    assert row['engine_document_id'] is None
    assert row['artifact_id'] is None

    table = await _reflect_table(conn, 'plugin_settings')
    row = (await conn.execute(sa.select(table).where(table.c.plugin_name == 'fixture-plugin'))).mappings().one()
    assert row['permission_declaration'] is None
    assert row['permission_grants'] == row['permission_snapshot'] == LEGACY_PERMISSIONS

    table = await _reflect_table(conn, 'bots')
    row = (await conn.execute(sa.select(table).where(table.c.uuid == BOT))).mappings().one()
    assert row['command_settings'] == {'enabled': True, 'prefixes': ['/'], 'processors': []}
    assert row['platform_command_sync'] == {}
    assert row['message_policy']['plugins'] == {
        'enable_all': False,
        'plugins': [{'author': 'fixture', 'name': 'plugin'}],
    }

    table = await _reflect_table(conn, 'legacy_pipelines')
    row = (await conn.execute(sa.select(table).where(table.c.uuid == PIPELINE))).mappings().one()
    assert row['message_policy_backup'] == LEGACY_POLICY

    # Exercise reads and writes through every column introduced by the
    # migrations, then restore the migration-produced values before the
    # downgrade checks run.
    knowledge_bases = await _reflect_table(conn, 'knowledge_bases')
    await conn.execute(
        knowledge_bases.update()
        .where(knowledge_bases.c.uuid == KNOWLEDGE_BASE)
        .values(initialized=False, deleting=False)
    )
    row = (
        await conn.execute(
            sa.select(knowledge_bases.c.initialized, knowledge_bases.c.deleting).where(
                knowledge_bases.c.uuid == KNOWLEDGE_BASE
            )
        )
    ).one()
    assert tuple(row) == (False, False)
    await conn.execute(
        knowledge_bases.update()
        .where(knowledge_bases.c.uuid == KNOWLEDGE_BASE)
        .values(initialized=True, deleting=False)
    )

    files = await _reflect_table(conn, 'knowledge_base_files')
    await conn.execute(
        files.update()
        .where(files.c.uuid == DOCUMENT)
        .values(engine_document_id='engine-document-roundtrip', artifact_id=None)
    )
    row = (
        await conn.execute(sa.select(files.c.engine_document_id, files.c.artifact_id).where(files.c.uuid == DOCUMENT))
    ).one()
    assert tuple(row) == ('engine-document-roundtrip', None)
    await conn.execute(files.update().where(files.c.uuid == DOCUMENT).values(engine_document_id=None, artifact_id=None))

    settings = await _reflect_table(conn, 'plugin_settings')
    await conn.execute(
        settings.update()
        .where(settings.c.plugin_name == 'fixture-plugin')
        .values(
            permission_declaration={'fixture': 'declared'},
            permission_grants={'fixture': 'granted'},
            permission_snapshot={'fixture': 'snapshot'},
        )
    )
    row = (
        await conn.execute(
            sa.select(
                settings.c.permission_declaration,
                settings.c.permission_grants,
                settings.c.permission_snapshot,
            ).where(settings.c.plugin_name == 'fixture-plugin')
        )
    ).one()
    assert tuple(row) == (
        {'fixture': 'declared'},
        {'fixture': 'granted'},
        {'fixture': 'snapshot'},
    )
    await conn.execute(
        settings.update()
        .where(settings.c.plugin_name == 'fixture-plugin')
        .values(
            permission_declaration=None, permission_grants=LEGACY_PERMISSIONS, permission_snapshot=LEGACY_PERMISSIONS
        )
    )

    bots = await _reflect_table(conn, 'bots')
    bot = (await conn.execute(sa.select(bots).where(bots.c.uuid == BOT))).mappings().one()
    original_policy = copy.deepcopy(bot['message_policy'])
    await conn.execute(
        bots.update()
        .where(bots.c.uuid == BOT)
        .values(
            command_settings={'enabled': False, 'prefixes': ['?'], 'processors': []},
            platform_command_sync={'fixture': 'synchronized'},
            message_policy={**original_policy, '_roundtrip': True},
        )
    )
    row = (
        await conn.execute(
            sa.select(bots.c.command_settings, bots.c.platform_command_sync, bots.c.message_policy).where(
                bots.c.uuid == BOT
            )
        )
    ).one()
    assert tuple(row) == (
        {'enabled': False, 'prefixes': ['?'], 'processors': []},
        {'fixture': 'synchronized'},
        {**original_policy, '_roundtrip': True},
    )
    await conn.execute(
        bots.update()
        .where(bots.c.uuid == BOT)
        .values(
            command_settings={'enabled': True, 'prefixes': ['/'], 'processors': []},
            platform_command_sync={},
            message_policy=original_policy,
        )
    )

    pipelines = await _reflect_table(conn, 'legacy_pipelines')
    await conn.execute(
        pipelines.update()
        .where(pipelines.c.uuid == PIPELINE)
        .values(message_policy_backup={**LEGACY_POLICY, '_roundtrip': True})
    )
    backup = await conn.scalar(sa.select(pipelines.c.message_policy_backup).where(pipelines.c.uuid == PIPELINE))
    assert backup == {**LEGACY_POLICY, '_roundtrip': True}
    await conn.execute(
        pipelines.update().where(pipelines.c.uuid == PIPELINE).values(message_policy_backup=LEGACY_POLICY)
    )


async def _seed_populated_data(engine) -> None:
    config = {'sentinel': 'pipeline-config', **LEGACY_POLICY}
    async with engine.begin() as conn:
        await _insert(
            conn,
            'users',
            uuid=ACCOUNT,
            user='owner@example.com',
            normalized_email='owner@example.com',
            password='historical-password',
            status='active',
            source='local',
        )
        await _insert(
            conn,
            'workspaces',
            uuid=WORKSPACE,
            instance_uuid='populated-roundtrip',
            name='Historical workspace',
            slug='historical-workspace',
            created_by_account_uuid=ACCOUNT,
            source='local',
        )
        await _insert(
            conn,
            'workspace_memberships',
            uuid=MEMBERSHIP,
            workspace_uuid=WORKSPACE,
            account_uuid=ACCOUNT,
            role='owner',
            status='active',
            source='local',
        )
        await _insert(
            conn,
            'legacy_pipelines',
            uuid=PIPELINE,
            workspace_uuid=WORKSPACE,
            name='Historical pipeline',
            description='pipeline data survives round trip',
            for_version='4',
            is_default=True,
            stages=['ResponseWrapper'],
            config=config,
            extensions_preferences={
                'enable_all_plugins': False,
                'plugins': [{'author': 'fixture', 'name': 'plugin'}],
            },
        )
        await _insert(
            conn,
            'bots',
            uuid=BOT,
            workspace_uuid=WORKSPACE,
            name='Historical bot',
            description='bot data survives round trip',
            adapter='fixture',
            adapter_config={'token': 'fixture-token'},
            enable=True,
            event_bindings=[
                {
                    'id': 'route-populated',
                    'event_pattern': 'message.*',
                    'target_type': 'pipeline',
                    'target_uuid': PIPELINE,
                    'enabled': True,
                }
            ],
        )
        await _insert(
            conn,
            'plugin_settings',
            workspace_uuid=WORKSPACE,
            plugin_author='fixture',
            plugin_name='fixture-plugin',
            installation_uuid='16680000-0000-4000-8000-000000000004',
            artifact_digest='a' * 64,
            runtime_revision=1,
            enabled=True,
            priority=4,
            config={'sentinel': 'plugin-config'},
            install_source='fixture',
            install_info={'source': 'historical'},
        )
        await _insert(
            conn,
            'binary_storages',
            workspace_uuid=WORKSPACE,
            unique_key='plugin-state',
            key='state.json',
            owner_type='plugin',
            owner='fixture/fixture-plugin',
            value=b'historical-plugin-state',
        )
        await _insert(
            conn,
            'knowledge_bases',
            uuid=KNOWLEDGE_BASE,
            workspace_uuid=WORKSPACE,
            name='Historical knowledge base',
            description='knowledge data survives round trip',
            collection_id='collection-populated',
            creation_settings={'chunk_size': 512},
            retrieval_settings={'top_k': 4},
        )
        await _insert(
            conn,
            'knowledge_base_files',
            uuid=DOCUMENT,
            workspace_uuid=WORKSPACE,
            kb_id=KNOWLEDGE_BASE,
            file_name='historical.md',
            extension='.md',
            status='completed',
        )
        await _insert(
            conn,
            'knowledge_base_chunks',
            uuid=CHUNK,
            workspace_uuid=WORKSPACE,
            file_id=DOCUMENT,
            text='historical document content',
        )
        await _insert(
            conn,
            'agent_run',
            run_id=RUN,
            event_id='event-populated',
            runner_id='fixture-runner',
            conversation_id='conversation-populated',
            workspace_id=WORKSPACE,
            bot_id=BOT,
            status='completed',
            status_reason='historical run',
            queue_name='fixture',
            priority=7,
            dispatch_attempts=1,
            created_at=datetime.datetime(2026, 11, 1, 12, 0, 0),
            updated_at=datetime.datetime(2026, 11, 1, 12, 0, 1),
            metadata_json=json.dumps({'sentinel': 'run-metadata'}),
        )
        await _insert(
            conn,
            'agent_run_event',
            run_id=RUN,
            sequence=1,
            type='completed',
            data_json=json.dumps({'reply': 'historical reply'}),
            source='fixture',
            created_at=datetime.datetime(2026, 11, 1, 12, 0, 1),
        )


async def _assert_head_data(conn, baseline: dict[str, dict[str, object]], updated_plugin_config: dict) -> None:
    await _assert_preserved(conn, baseline)
    await _assert_schema_contract(conn)
    await _assert_relationships(conn)
    await _assert_pg_constraints(conn)

    pipeline_table = await _reflect_table(conn, 'legacy_pipelines')
    pipeline = (
        (
            await conn.execute(
                sa.select(pipeline_table.c.config, pipeline_table.c.stages).where(pipeline_table.c.uuid == PIPELINE)
            )
        )
        .mappings()
        .one()
    )
    assert pipeline['config']['sentinel'] == 'pipeline-config'
    assert 'trigger' not in pipeline['config'] and 'safety' not in pipeline['config']
    assert 'speech' in pipeline['config']
    assert {'SpeechRecognitionStage', 'TextToSpeechStage'} <= set(pipeline['stages'])

    bot_table = await _reflect_table(conn, 'bots')
    bot = (await conn.execute(sa.select(bot_table.c.event_bindings).where(bot_table.c.uuid == BOT))).scalar_one()
    route = bot[0]
    assert route['event_pattern'] == 'message.received'
    assert route['policy']['trigger'] == LEGACY_POLICY['trigger']
    assert route['policy']['safety'] == LEGACY_POLICY['safety']

    settings_table = await _reflect_table(conn, 'plugin_settings')
    settings = (
        await conn.execute(sa.select(settings_table.c.config).where(settings_table.c.plugin_name == 'fixture-plugin'))
    ).scalar_one()
    assert settings == updated_plugin_config


async def _assert_downgraded_data(conn, baseline: dict[str, dict[str, object]], updated_plugin_config: dict) -> None:
    current = await _snapshot(conn)
    await _assert_preserved(conn, baseline)
    await _assert_relationships(conn)
    await _assert_pg_constraints(conn)

    bots_columns = {column['name'] for column in await conn.run_sync(lambda sync: sa.inspect(sync).get_columns('bots'))}
    pipeline_columns = {
        column['name'] for column in await conn.run_sync(lambda sync: sa.inspect(sync).get_columns('legacy_pipelines'))
    }
    assert 'message_policy' not in bots_columns
    assert 'message_policy_backup' not in pipeline_columns
    assert current['legacy_pipelines']['config']['sentinel'] == 'pipeline-config'
    assert current['legacy_pipelines']['config']['trigger'] == LEGACY_POLICY['trigger']
    assert current['legacy_pipelines']['config']['safety'] == LEGACY_POLICY['safety']
    assert 'speech' in current['legacy_pipelines']['config']

    route = current['bots']['event_bindings'][0]
    assert route['event_pattern'] == 'message.received'
    assert 'policy' not in route
    assert current['plugin_settings']['config'] == updated_plugin_config


async def run_populated_roundtrip(engine) -> None:
    """Run the complete populated migration loop against one database engine."""
    fixture = json.loads((FIXTURES / 'beta_schema.json').read_text())
    async with engine.begin() as conn:
        for statement in fixture['dialects'][engine.dialect.name]:
            await conn.exec_driver_sql(statement)

    await run_alembic_upgrade(engine, HISTORICAL_REVISION)
    assert await get_alembic_current(engine) == HISTORICAL_REVISION
    await _seed_populated_data(engine)
    updated_plugin_config = {'sentinel': 'updated-after-upgrade'}

    async with engine.connect() as conn:
        counts_before = await _count_rows(conn)
        baseline = await _snapshot(conn)
        await _assert_relationships(conn)
        if engine.dialect.name == 'sqlite':
            assert (await conn.exec_driver_sql('PRAGMA foreign_key_check')).all() == []

    await run_alembic_upgrade(engine, 'head')
    assert await get_alembic_current(engine) == get_alembic_head()
    async with engine.connect() as conn:
        assert await _count_rows(conn) == counts_before
        await _assert_head_data(conn, baseline, baseline['plugin_settings']['config'])
        plugin_settings = await _reflect_table(conn, 'plugin_settings')
        await conn.execute(
            plugin_settings.update()
            .where(plugin_settings.c.plugin_name == 'fixture-plugin')
            .values(config=updated_plugin_config)
        )
        await conn.commit()

    await run_alembic_downgrade(engine, ROLLBACK_REVISION)
    assert await get_alembic_current(engine) == ROLLBACK_REVISION
    async with engine.connect() as conn:
        assert await _count_rows(conn) == counts_before
        await _assert_downgraded_data(conn, baseline, updated_plugin_config)
        if engine.dialect.name == 'sqlite':
            assert (await conn.exec_driver_sql('PRAGMA foreign_key_check')).all() == []

    await run_alembic_upgrade(engine, 'head')
    assert await get_alembic_current(engine) == get_alembic_head()
    async with engine.connect() as conn:
        assert await _count_rows(conn) == counts_before
        await _assert_head_data(conn, baseline, updated_plugin_config)
        if engine.dialect.name == 'sqlite':
            assert (await conn.exec_driver_sql('PRAGMA foreign_key_check')).all() == []
