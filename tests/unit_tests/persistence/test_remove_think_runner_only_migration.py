"""0067: remove-think moves from the pipeline output policy into the Runner config.

Runs on SQLite always and on PostgreSQL when ``TEST_POSTGRES_URL`` is set.
"""

from __future__ import annotations

import importlib
import json
import os
import uuid
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import create_async_engine

migration = importlib.import_module('langbot.pkg.persistence.alembic.versions.0067_remove_think_runner_only')

LOCAL = 'plugin:langbot-team/LocalAgent/default'
CUSTOM = 'plugin:alice/custom/default'


def _config(runner: str, pipeline_value, runner_config: dict | None) -> dict:
    config: dict = {
        'ai': {'runner': {'id': runner}, 'runner_config': {}},
        'output': {'misc': {'track-function-calls': False, 'remove-think': pipeline_value}},
    }
    if runner_config is not None:
        config['ai']['runner_config'][runner] = runner_config
    return config


SEED = {
    # The LANG-877 shape: visible switch on, hidden LocalAgent copy off.
    'drifted': _config(LOCAL, True, {'timeout': 300, 'remove-think': False}),
    'both_on': _config(LOCAL, True, {'remove-think': True}),
    'pipeline_off_runner_on': _config(LOCAL, False, {'remove-think': True}),
    'string_true': _config(LOCAL, 'true', {}),
    # Unknown Runner without the field: nothing invented, key still dropped.
    'custom': _config(CUSTOM, True, {'api-key': ''}),
    'no_runner_config': _config(LOCAL, True, None),
}


@pytest.fixture(
    params=[
        'sqlite',
        pytest.param('postgresql', marks=[pytest.mark.daily_postgres, pytest.mark.contract('runner_config_migration')]),
    ]
)
async def database(request, tmp_path):
    if request.param == 'sqlite':
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "remove_think.db"}')
        schema_name = None
    else:
        url = os.environ.get('TEST_POSTGRES_URL')
        if not url:
            pytest.skip('TEST_POSTGRES_URL not set')
        engine = create_async_engine(url)
        schema_name = f'remove_think_{uuid.uuid4().hex[:12]}'
        async with engine.begin() as conn:
            await conn.execute(sa.text(f'CREATE SCHEMA {schema_name}'))

    async def run(fn):
        async with engine.begin() as conn:
            if schema_name:
                await conn.execute(sa.text(f'SET LOCAL search_path TO {schema_name}'))
            return await conn.run_sync(fn)

    try:
        yield run
    finally:
        if schema_name:
            async with engine.begin() as conn:
                await conn.execute(sa.text(f'DROP SCHEMA {schema_name} CASCADE'))
        await engine.dispose()


def _pipelines(metadata: sa.MetaData, text_json: bool = False) -> sa.Table:
    return sa.Table(
        'legacy_pipelines',
        metadata,
        sa.Column('uuid', sa.String, primary_key=True),
        sa.Column('workspace_uuid', sa.String),
        sa.Column('config', sa.Text if text_json else sa.JSON),
    )


def _step(conn, step) -> None:
    with patch.object(migration, 'op', Operations(MigrationContext.configure(conn))):
        step()


def _configs(conn) -> dict[str, dict]:
    rows = conn.execute(sa.text('SELECT uuid, config FROM legacy_pipelines')).mappings().all()
    return {row['uuid']: json.loads(row['config']) if isinstance(row['config'], str) else row['config'] for row in rows}


@pytest.mark.asyncio
@pytest.mark.parametrize('text_json', [False, True])
async def test_upgrade_moves_pipeline_switch_into_runner(database, text_json):
    def scenario(conn):
        metadata = sa.MetaData()
        table = _pipelines(metadata, text_json)
        metadata.create_all(conn)
        for name, config in SEED.items():
            value = json.dumps(config) if text_json else config
            conn.execute(table.insert().values(uuid=name, workspace_uuid='ws', config=value))

        _step(conn, migration.upgrade)
        migrated = _configs(conn)
        _step(conn, migration.upgrade)  # idempotent
        assert _configs(conn) == migrated
        return migrated

    migrated = await database(scenario)

    for config in migrated.values():
        assert 'remove-think' not in config['output']['misc']
        assert config['output']['misc']['track-function-calls'] is False
    assert migrated['drifted']['ai']['runner_config'][LOCAL] == {'timeout': 300, 'remove-think': True}
    assert migrated['both_on']['ai']['runner_config'][LOCAL] == {'remove-think': True}
    # The Runner field already governed the reply here; keep it.
    assert migrated['pipeline_off_runner_on']['ai']['runner_config'][LOCAL] == {'remove-think': True}
    assert migrated['string_true']['ai']['runner_config'][LOCAL] == {'remove-think': True}
    assert migrated['custom']['ai']['runner_config'][CUSTOM] == {'api-key': ''}
    assert migrated['no_runner_config']['ai']['runner_config'] == {}


@pytest.mark.asyncio
async def test_downgrade_restores_pipeline_key_from_runner(database):
    def scenario(conn):
        metadata = sa.MetaData()
        table = _pipelines(metadata)
        metadata.create_all(conn)
        for name, config in SEED.items():
            conn.execute(table.insert().values(uuid=name, workspace_uuid='ws', config=config))
        _step(conn, migration.upgrade)
        _step(conn, migration.downgrade)
        return _configs(conn)

    restored = await database(scenario)

    assert restored['drifted']['output']['misc']['remove-think'] is True
    assert restored['pipeline_off_runner_on']['output']['misc']['remove-think'] is True
    assert restored['custom']['output']['misc']['remove-think'] is False


@pytest.mark.asyncio
async def test_upgrade_without_pipeline_table_is_a_no_op(database):
    def scenario(conn):
        _step(conn, migration.upgrade)
        return sa.inspect(conn).has_table('legacy_pipelines')

    assert await database(scenario) is False
