import importlib
from unittest.mock import patch

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def columns(connection):
    return [column['name'] for column in sa.inspect(connection).get_columns('workflows')]


def test_drop_workflow_is_enabled_keeps_rows_and_downgrades():
    migration = importlib.import_module('langbot.pkg.persistence.alembic.versions.0074_drop_workflow_is_enabled')
    assert migration.down_revision == '0073_message_conversion'
    engine = sa.create_engine('sqlite://')
    metadata = sa.MetaData()
    workflows = sa.Table(
        'workflows',
        metadata,
        sa.Column('uuid', sa.String(), primary_key=True),
        sa.Column('name', sa.String(), nullable=False),
        sa.Column('is_enabled', sa.Boolean, nullable=False, server_default=sa.true()),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(workflows.insert().values(uuid='off', name='Built by the assistant', is_enabled=False))
        with patch.object(migration, 'op', Operations(MigrationContext.configure(connection))):
            migration.upgrade()
            migration.upgrade()
            assert columns(connection) == ['uuid', 'name']
            assert connection.execute(sa.text('select name from workflows')).scalar_one() == 'Built by the assistant'
            migration.downgrade()
            migration.downgrade()
            assert columns(connection) == ['uuid', 'name', 'is_enabled']
            assert connection.execute(sa.text('select is_enabled from workflows')).scalar_one() == 1


def test_drop_workflow_is_enabled_without_the_table():
    migration = importlib.import_module('langbot.pkg.persistence.alembic.versions.0074_drop_workflow_is_enabled')
    engine = sa.create_engine('sqlite://')
    with engine.begin() as connection:
        with patch.object(migration, 'op', Operations(MigrationContext.configure(connection))):
            migration.upgrade()
            migration.downgrade()
        assert not sa.inspect(connection).has_table('workflows')
