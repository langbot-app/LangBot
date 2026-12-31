import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.persistence.alembic_runner import run_alembic_upgrade, run_alembic_downgrade, run_alembic_stamp


@pytest.fixture(params=['sqlite', 'postgres'])
async def workflow_engine(tmp_path, request):
    url = f'sqlite+aiosqlite:///{tmp_path / "workflow.db"}'
    admin_engine = None
    options = {}
    if request.param == 'postgres':
        url = os.environ.get('TEST_POSTGRES_URL')
        if not url:
            pytest.skip('TEST_POSTGRES_URL not set')
        admin_engine = create_async_engine(url)
        schema = f'workflow_test_{uuid.uuid4().hex}'
        async with admin_engine.begin() as connection:
            await connection.execute(sa.text(f'CREATE SCHEMA {schema}'))
        options = {'connect_args': {'server_settings': {'search_path': schema}}}
    engine = create_async_engine(url, **options)
    try:
        yield engine
    finally:
        await engine.dispose()
        if admin_engine is not None:
            async with admin_engine.begin() as connection:
                await connection.execute(sa.text(f'DROP SCHEMA {schema} CASCADE'))
            await admin_engine.dispose()


@pytest.mark.asyncio
async def test_workflow_upgrade_without_workspace_table(workflow_engine):
    await run_alembic_stamp(workflow_engine, '0060_bot_plugin_selection')
    await run_alembic_upgrade(workflow_engine, '0061_workflow_tables')
    async with workflow_engine.connect() as connection:
        tables = await connection.run_sync(lambda conn: set(sa.inspect(conn).get_table_names()))
        assert tables == {'alembic_version'}
    await run_alembic_downgrade(workflow_engine, '0060_bot_plugin_selection')


async def test_version_table_upgrade(workflow_engine):
    engine = workflow_engine
    async with engine.begin() as conn:
        await conn.execute(sa.text('CREATE TABLE workspaces (uuid VARCHAR(36) PRIMARY KEY)'))
        await conn.execute(sa.text('CREATE TABLE workflows (uuid VARCHAR(255) PRIMARY KEY)'))
        await conn.execute(sa.text('CREATE TABLE workflow_executions (uuid VARCHAR(255) PRIMARY KEY)'))
        await conn.execute(sa.text("INSERT INTO workspaces VALUES ('a'), ('b')"))
    await run_alembic_stamp(engine, '0064_assistant_turns')
    await run_alembic_upgrade(engine, '0066_workflow_last_wait')
    async with engine.begin() as conn:
        await conn.execute(
            sa.text("INSERT INTO workflow_tables (uuid,workspace_uuid,name,columns) VALUES ('t','a','Table','[]')")
        )
        await conn.execute(sa.text('DROP TABLE workflow_table_rows'))
    await run_alembic_stamp(engine, '0064_assistant_turns')
    await run_alembic_upgrade(engine, '0066_workflow_last_wait')
    async with engine.begin() as conn:
        assert (await conn.execute(sa.text('SELECT name FROM workflow_tables'))).scalar_one() == 'Table'
        await conn.execute(sa.text('SELECT last_wait_at FROM workflow_executions'))
        if engine.dialect.name == 'postgresql':
            role = 'reader_' + uuid.uuid4().hex
            schema = (await conn.execute(sa.text('SELECT current_schema()'))).scalar_one()
            await conn.execute(sa.text(f'CREATE ROLE {role}'))
            await conn.execute(sa.text(f'GRANT USAGE ON SCHEMA {schema} TO {role}'))
            await conn.execute(sa.text(f'GRANT SELECT,INSERT ON ALL TABLES IN SCHEMA {schema} TO {role}'))
            await conn.execute(sa.text(f'SET LOCAL ROLE {role}'))
            await conn.execute(sa.text("SET LOCAL langbot.workspace_uuid = 'b'"))
            assert not (await conn.execute(sa.text('SELECT uuid FROM workflow_tables'))).all()
            with pytest.raises(DBAPIError, match='row-level security'):
                async with conn.begin_nested():
                    await conn.execute(
                        sa.text(
                            "INSERT INTO workflow_table_rows (uuid,workspace_uuid,table_uuid,data) VALUES ('r','a','t','{}')"
                        )
                    )
            await conn.execute(sa.text('RESET ROLE'))
            await conn.execute(sa.text(f'DROP OWNED BY {role}'))
            await conn.execute(sa.text(f'DROP ROLE {role}'))
    await run_alembic_downgrade(engine, '0064_assistant_turns')


@pytest.mark.asyncio
async def test_dispatch_checkpoint_upgrade_preserves_old_steps(workflow_engine):
    engine = workflow_engine
    async with engine.begin() as connection:
        await connection.execute(sa.text('CREATE TABLE workflow_execution_steps (id INTEGER PRIMARY KEY)'))
        await connection.execute(sa.text('INSERT INTO workflow_execution_steps (id) VALUES (1)'))
    await run_alembic_stamp(engine, '0081_editor_revisions')
    await run_alembic_upgrade(engine, '0082_workflow_agent_dispatch')
    async with engine.connect() as connection:
        assert (
            await connection.execute(sa.text('SELECT agent_dispatch FROM workflow_execution_steps'))
        ).scalar_one() is None
    await run_alembic_downgrade(engine, '0081_editor_revisions')
    async with engine.connect() as connection:
        assert (await connection.execute(sa.text('SELECT * FROM workflow_execution_steps'))).one() == (1,)


@pytest.mark.asyncio
async def test_workflow_upgrade_and_downgrade(workflow_engine):
    engine = workflow_engine
    tables = {'workflows', 'workflow_memory', 'workflow_executions', 'workflow_execution_steps'}
    try:
        async with engine.begin() as connection:
            await connection.execute(sa.text('CREATE TABLE workspaces (uuid VARCHAR(36) PRIMARY KEY)'))
        await run_alembic_stamp(engine, '0060_bot_plugin_selection')
        await run_alembic_upgrade(engine, '0062_workflow_memory_expiry')
        async with engine.connect() as connection:
            actual = await connection.run_sync(lambda conn: set(sa.inspect(conn).get_table_names()))
            assert tables <= actual
            for table in tables:
                columns = await connection.run_sync(lambda conn: sa.inspect(conn).get_columns(table))
                workspace_column = next(column for column in columns if column['name'] == 'workspace_uuid')
                assert not workspace_column['nullable']
            columns = await connection.run_sync(lambda conn: sa.inspect(conn).get_columns('workflow_memory'))
            assert 'expires_at' in {column['name'] for column in columns}
            if engine.dialect.name == 'postgresql':
                policies = await connection.execute(
                    sa.text("SELECT tablename FROM pg_policies WHERE policyname = 'langbot_workspace_isolation'")
                )
                assert tables <= set(policies.scalars())
        await run_alembic_downgrade(engine, '0060_bot_plugin_selection')
        async with engine.connect() as connection:
            actual = await connection.run_sync(lambda conn: set(sa.inspect(conn).get_table_names()))
            assert tables.isdisjoint(actual)
    finally:
        await engine.dispose()
