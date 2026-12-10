import os

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.persistence.alembic_runner import run_alembic_stamp, run_alembic_upgrade
from langbot.pkg.persistence.mgr import PersistenceManager


@pytest.mark.parametrize('backend', ['sqlite', 'postgres'])
async def test_session_push_upgrade(tmp_path, backend):
    url = os.getenv('TEST_POSTGRES_URL') if backend == 'postgres' else f'sqlite+aiosqlite:///{tmp_path / "upgrade.db"}'
    if not url:
        pytest.skip('TEST_POSTGRES_URL not set')
    from uuid import uuid4

    namespace = 'push_' + uuid4().hex
    admin = create_async_engine(url)
    engine = admin
    try:
        if backend == 'postgres':
            async with admin.begin() as conn:
                await conn.execute(sa.text(f'CREATE SCHEMA {namespace}'))
            engine = create_async_engine(url, connect_args={'server_settings': {'search_path': namespace}})
        async with engine.begin() as conn:
            await conn.execute(sa.text('CREATE TABLE workspaces (uuid varchar(36) PRIMARY KEY)'))
            await conn.execute(
                sa.text(
                    'CREATE TABLE bots (uuid varchar(255) PRIMARY KEY, workspace_uuid varchar(36), UNIQUE(workspace_uuid, uuid))'
                )
            )
        await run_alembic_stamp(engine, '0067_remove_think_runner_only')
        await run_alembic_upgrade(engine, '0068_session_push_webhooks')
        async with engine.begin() as conn:
            fks = await conn.run_sync(lambda sync: sa.inspect(sync).get_foreign_keys('session_push_webhooks'))
            assert {fk['referred_table'] for fk in fks if fk['options']['ondelete'] == 'CASCADE'} == {
                'bots',
                'workspaces',
            }
            if backend == 'postgres':
                policies = await conn.execute(
                    sa.text(
                        "SELECT policyname, qual, with_check FROM pg_policies WHERE schemaname=:schema AND tablename='session_push_webhooks'"
                    ),
                    {'schema': namespace},
                )
                expected = PersistenceManager._expected_postgres_tenant_policies()['session_push_webhooks']
                assert {name: (using, check) for name, using, check in policies} == {
                    name: (policy['using_expression'], policy['check_expression']) for name, policy in expected.items()
                }
    finally:
        await engine.dispose()
        if backend == 'postgres':
            async with admin.begin() as conn:
                await conn.execute(sa.text(f'DROP SCHEMA {namespace} CASCADE'))
            await admin.dispose()
