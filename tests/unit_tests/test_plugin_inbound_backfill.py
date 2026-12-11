import datetime
import importlib

import sqlalchemy as sa


def test_monitoring_and_usage_clocks_are_scoped_to_instance():
    migration = importlib.import_module('langbot.pkg.persistence.alembic.versions.0070_backfill_plugin_inbound')
    with sa.create_engine('sqlite://').begin() as conn:
        conn.exec_driver_sql(
            'CREATE TABLE workspace_metadata(workspace_uuid, key, value, PRIMARY KEY(workspace_uuid,key))'
        )
        conn.exec_driver_sql(
            'CREATE TABLE workspace_message_usage_daily(workspace_uuid, usage_date DATE, message_count)'
        )
        conn.exec_driver_sql('CREATE TABLE monitoring_messages(workspace_uuid, timestamp DATETIME)')
        conn.exec_driver_sql('CREATE TABLE workspaces(uuid, instance_uuid, plugin_activity_observed_since DATETIME)')
        conn.exec_driver_sql(
            "INSERT INTO workspaces VALUES ('mon','a',NULL),('usage','a',NULL),('later_mon','a',NULL),('later_usage','a',NULL),('none','a',NULL),('empty','b',NULL)"
        )
        conn.exec_driver_sql(
            "INSERT INTO monitoring_messages VALUES ('mon','2020-01-03 06:00:00'),('later_mon','2020-01-04 01:02:03'),('later_usage','2020-01-04 01:00:00')"
        )
        conn.exec_driver_sql(
            "INSERT INTO workspace_message_usage_daily VALUES ('usage','2020-01-07',1),('later_mon','2020-01-03',1),('later_usage','2020-01-04',1)"
        )
        conn.exec_driver_sql("INSERT INTO monitoring_messages VALUES ('empty',NULL)")
        start = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        migration.backfill(conn)

        def clocks():
            return dict(conn.exec_driver_sql('SELECT uuid,plugin_activity_observed_since FROM workspaces').all())

        baseline = clocks()
        for scope in ('mon', 'usage', 'later_mon', 'later_usage', 'none'):
            assert datetime.datetime.fromisoformat(baseline[scope]) == datetime.datetime(2020, 1, 3)
        assert (
            start
            <= datetime.datetime.fromisoformat(baseline['empty'])
            <= datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        )
        for _ in range(2):
            assert dict(conn.exec_driver_sql('SELECT workspace_uuid,value FROM workspace_metadata').all()) == {
                'mon': '2020-01-03T06:00:00',
                'usage': '2020-01-07T23:59:59.999999',
                'later_mon': '2020-01-04T01:02:03',
                'later_usage': '2020-01-04T23:59:59.999999',
            }
            assert clocks() == baseline
            migration.backfill(conn)


def test_backfill_positive_days_without_replacing_precise_activity():
    migration = importlib.import_module('langbot.pkg.persistence.alembic.versions.0070_backfill_plugin_inbound')
    with sa.create_engine('sqlite://').begin() as conn:
        conn.exec_driver_sql(
            'CREATE TABLE workspace_metadata(workspace_uuid, key, value, PRIMARY KEY(workspace_uuid,key))'
        )
        conn.exec_driver_sql(
            'CREATE TABLE workspace_message_usage_daily(workspace_uuid, usage_date DATE, message_count)'
        )
        conn.exec_driver_sql("""INSERT INTO workspace_message_usage_daily VALUES
            ('a','2026-12-01',2),('a','2026-12-05',1),('a','2026-12-09',0),('zero','2026-12-07',0),
            ('new','2026-12-03',1),('same','2026-12-03',1),('older','2026-12-03',1)""")
        for scope, day in [('new', '04'), ('same', '03'), ('older', '02')]:
            conn.exec_driver_sql(
                'INSERT INTO workspace_metadata VALUES(?,?,?)',
                (scope, 'plugins.idle.last_inbound_at', f'2026-12-{day}T12:00:00'),
            )
        for _ in range(2):
            migration.backfill(conn)
            assert dict(conn.exec_driver_sql('SELECT workspace_uuid,value FROM workspace_metadata').all()) == {
                'a': '2026-12-05T23:59:59.999999',
                'new': '2026-12-04T12:00:00',
                'same': '2026-12-03T12:00:00',
                'older': '2026-12-03T23:59:59.999999',
            }
        start = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        conn.exec_driver_sql(
            'INSERT INTO workspace_message_usage_daily VALUES(?,?,1)', ('today', start.date().isoformat())
        )
        migration.backfill(conn)
        value = conn.exec_driver_sql("SELECT value FROM workspace_metadata WHERE workspace_uuid='today'").scalar_one()
        assert (
            start <= datetime.datetime.fromisoformat(value) <= datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        )
