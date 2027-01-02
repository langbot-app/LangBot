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


async def test_workflow_delegation_upgrade_and_rollback_preserve_existing_runs(workflow_engine):
    engine = workflow_engine
    async with engine.begin() as conn:
        await conn.execute(sa.text('CREATE TABLE workflows (uuid VARCHAR(255) PRIMARY KEY)'))
        await conn.execute(
            sa.text(
                'CREATE TABLE workflow_executions (uuid VARCHAR(255) PRIMARY KEY, workspace_uuid VARCHAR(36), status VARCHAR(255))'
            )
        )
        await conn.execute(sa.text("INSERT INTO workflows VALUES ('old')"))
        await conn.execute(sa.text("INSERT INTO workflow_executions VALUES ('run','w','completed')"))
    await run_alembic_stamp(engine, '0082_runtime_pairing')
    await run_alembic_upgrade(engine, '0083_workflow_delegation')
    async with engine.begin() as conn:
        assert (await conn.execute(sa.text('SELECT uuid, delegation_approval FROM workflows'))).one() == ('old', None)
        assert (
            await conn.execute(
                sa.text('SELECT uuid,status,lease_until,lease_token,continuation FROM workflow_executions')
            )
        ).one() == ('run', 'completed', None, None, None)
        indexes = await conn.run_sync(lambda c: sa.inspect(c).get_indexes('workflow_executions'))
        assert any(i['name'] == 'ix_workflow_resume' for i in indexes)
    await run_alembic_downgrade(engine, '0082_runtime_pairing')
    async with engine.connect() as conn:
        assert (await conn.execute(sa.text('SELECT * FROM workflow_executions'))).one() == ('run', 'w', 'completed')
        assert (await conn.execute(sa.text('SELECT * FROM workflows'))).one() == ('old',)


@pytest.mark.parametrize('origin', ['0083_workflow_delegation', '0083_merge_runtime_models'])
async def test_workflow_and_runtime_candidate_histories_converge(workflow_engine, origin):
    """An old Workflow database has pairing but still has llm_models.abilities."""
    from langbot.pkg.persistence.alembic_runner import get_alembic_current, get_alembic_head

    engine = workflow_engine
    old_workflow = origin == '0083_workflow_delegation'
    async with engine.begin() as conn:
        for ddl in (
            'CREATE TABLE workspaces (uuid VARCHAR(36) PRIMARY KEY)',
            'CREATE TABLE users (uuid VARCHAR(36) PRIMARY KEY)',
            'CREATE TABLE api_keys (uuid VARCHAR(36) PRIMARY KEY, workspace_uuid VARCHAR(36), '
            'key_hash VARCHAR(128), status VARCHAR(16), expires_at TIMESTAMP)',
            'CREATE TABLE llm_models (uuid VARCHAR(36) PRIMARY KEY, abilities JSON NOT NULL, context_length INTEGER)',
            'CREATE TABLE workflows (uuid VARCHAR(36) PRIMARY KEY)',
            'CREATE TABLE workflow_executions (uuid VARCHAR(36) PRIMARY KEY, workspace_uuid VARCHAR(36), status VARCHAR(32))',
            "INSERT INTO workspaces VALUES ('w')",
            "INSERT INTO llm_models VALUES ('model', '[\"vision\"]', 32768)",
            "INSERT INTO workflows VALUES ('flow')",
            "INSERT INTO workflow_executions VALUES ('run','w','running')",
        ):
            await conn.execute(sa.text(ddl))
    await run_alembic_stamp(engine, '0081_editor_revisions')
    await run_alembic_upgrade(engine, origin)
    async with engine.begin() as conn:
        cols = await conn.run_sync(lambda c: sa.inspect(c).get_columns('llm_models'))
        assert ('abilities' in {col['name'] for col in cols}) == old_workflow
        await conn.execute(
            sa.text("INSERT INTO api_keys (uuid,workspace_uuid,status,runtime_id) VALUES ('k','w','active','desk')")
        )
        await conn.execute(
            sa.text(
                'INSERT INTO execution_runtimes (workspace_uuid,runtime_id,name,paired,shared,inventory) '
                "VALUES ('w','desk','Desk',TRUE,FALSE,'{}')"
            )
        )
        if old_workflow:
            await conn.execute(sa.text("""UPDATE workflows SET delegation_approval='{"scope": "saved"}'"""))
            await conn.execute(
                sa.text(
                    """UPDATE workflow_executions SET continuation='{"step": "collect"}', """
                    "lease_token='owner', lease_until='2031-01-01 00:00:00'"
                )
            )

    async def assert_state():
        assert await get_alembic_current(engine) == get_alembic_head()
        async with engine.connect() as conn:
            cols = await conn.run_sync(lambda c: sa.inspect(c).get_columns('llm_models'))
            assert 'abilities' not in {col['name'] for col in cols}
            assert (await conn.execute(sa.text('SELECT uuid, context_length FROM llm_models'))).one() == (
                'model',
                32768,
            )
            assert (await conn.execute(sa.text('SELECT runtime_id, status FROM api_keys'))).one() == ('desk', 'active')
            assert (await conn.execute(sa.text('SELECT runtime_id, name FROM execution_runtimes'))).one() == (
                'desk',
                'Desk',
            )
            indexes = await conn.run_sync(lambda c: sa.inspect(c).get_indexes('workflow_executions'))
            assert any(
                i['name'] == 'ix_workflow_resume' and i['column_names'] == ['workspace_uuid', 'status', 'lease_until']
                for i in indexes
            )
            approval = (
                await conn.execute(
                    sa.text('SELECT delegation_approval FROM workflows').columns(delegation_approval=sa.JSON())
                )
            ).scalar_one()
            row = (
                await conn.execute(
                    sa.text(
                        'SELECT uuid, status, continuation, lease_token, lease_until FROM workflow_executions'
                    ).columns(continuation=sa.JSON(), lease_until=sa.DateTime())
                )
            ).one()
            assert row[:2] == ('run', 'running')
            if old_workflow:
                assert approval == {'scope': 'saved'}
                assert row.continuation == {'step': 'collect'} and row.lease_token == 'owner'
                assert row.lease_until.isoformat() == '2031-01-01T00:00:00'
            else:
                assert approval is None and row[2:] == (None, None, None)

    await run_alembic_upgrade(engine)
    await run_alembic_upgrade(engine)
    await assert_state()
    with pytest.raises(RuntimeError, match='Revoke paired runtime'):
        await run_alembic_downgrade(engine, '0081_editor_revisions')
    await assert_state()
    # A permitted downgrade removes the new schema but keeps the legacy rows.
    async with engine.begin() as conn:
        await conn.execute(sa.text("UPDATE api_keys SET status='revoked' WHERE uuid='k'"))
        await conn.execute(sa.text("UPDATE workflow_executions SET status='completed' WHERE uuid='run'"))
    await run_alembic_downgrade(engine, '0081_editor_revisions')
    assert await get_alembic_current(engine) == '0081_editor_revisions'
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda c: sa.inspect(c).get_table_names())
        assert 'execution_runtimes' not in tables
        assert (await conn.execute(sa.text('SELECT * FROM workflows'))).one() == ('flow',)
        assert (await conn.execute(sa.text('SELECT * FROM workflow_executions'))).one() == ('run', 'w', 'completed')
        assert (await conn.execute(sa.text('SELECT status FROM api_keys'))).scalar_one() == 'revoked'
        model = sa.text('SELECT context_length, abilities FROM llm_models').columns(abilities=sa.JSON())
        assert (await conn.execute(model)).one() == (32768, [])
    await run_alembic_upgrade(engine)
    assert await get_alembic_current(engine) == get_alembic_head()
    async with engine.connect() as conn:
        assert (await conn.execute(sa.text('SELECT delegation_approval FROM workflows'))).scalar_one() is None
        assert (await conn.execute(sa.text('SELECT continuation FROM workflow_executions'))).scalar_one() is None
