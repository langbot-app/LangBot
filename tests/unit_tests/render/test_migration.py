import importlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_legacy_strategy_without_threshold_keeps_legacy_default():
    from langbot.pkg.message_policy.schema import normalize_conversion

    legacy = {'output': {'long-text-processing': {'strategy': 'image'}}}
    expected = {'output': {'message-conversion': {'strategy': 'image', 'threshold': 1000}}}
    migration = importlib.import_module('langbot.pkg.persistence.alembic.versions.0073_message_conversion')
    assert (
        migration.rename(legacy, 'long-text-processing', 'message-conversion')
        == normalize_conversion(legacy)
        == expected
    )


def test_upgrade_preserves_each_threshold_and_partial_route():
    migration = importlib.import_module('langbot.pkg.persistence.alembic.versions.0073_message_conversion')
    engine = sa.create_engine('sqlite://')
    with engine.begin() as conn:
        bots = sa.Table(
            'bots',
            sa.MetaData(),
            sa.Column('uuid', sa.String, primary_key=True),
            sa.Column('message_policy', sa.JSON),
            sa.Column('event_bindings', sa.JSON),
        )
        bots.create(conn)
        old = {'output': {'long-text-processing': {'threshold': 901, 'strategy': 'image'}}}
        route = {'id': 'r', 'policy': {'output': {'long-text-processing': {'threshold': 22}}}}
        conn.execute(bots.insert().values(uuid='bot', message_policy=old, event_bindings=[route]))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            row = conn.execute(sa.select(bots)).one()
            assert row.message_policy == {'output': {'message-conversion': {'threshold': 901, 'strategy': 'image'}}}
            assert row.event_bindings[0]['policy'] == {'output': {'message-conversion': {'threshold': 22}}}
            migration.downgrade()
        row = conn.execute(sa.select(bots)).one()
        assert (row.message_policy, row.event_bindings) == (old, [route])
