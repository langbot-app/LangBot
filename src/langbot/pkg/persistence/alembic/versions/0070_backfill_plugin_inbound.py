from datetime import datetime, time, timezone
from importlib import import_module

from alembic import op
import sqlalchemy as sa

revision = '0070_backfill_plugin_inbound'
down_revision = '0069_plugin_tombstone'
branch_labels = None
depends_on = None

TABLES = ('workspace_metadata', 'workspace_message_usage_daily', 'monitoring_messages', 'workspaces')


def backfill(connection):
    inspector = sa.inspect(connection)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    first_by_workspace = {}
    for table, earliest, latest, day_only in (
        (
            'workspace_message_usage_daily',
            'min(usage_date)',
            'max(case when message_count > 0 then usage_date end)',
            True,
        ),
        ('monitoring_messages', 'min(timestamp)', 'max(timestamp)', False),
    ):
        if not inspector.has_table(table):
            continue
        rows = connection.execute(
            sa.text(f'SELECT workspace_uuid, {earliest}, {latest} FROM {table} GROUP BY workspace_uuid')
        )
        activity = []
        for workspace, first, last in rows:
            if first is None or workspace is None:
                continue
            day = min(datetime.fromisoformat(str(first)).date(), now.date())
            first_by_workspace[workspace] = min(day, first_by_workspace.get(workspace, day))
            if last is not None:
                stamp = datetime.fromisoformat(str(last))
                if day_only:
                    stamp = datetime.combine(stamp.date(), time.max)
                activity.append({'workspace': workspace, 'value': min(stamp, now).isoformat()})
        if activity and inspector.has_table('workspace_metadata'):
            newer = (
                'substr(workspace_metadata.value,1,10) < substr(excluded.value,1,10)'
                if day_only
                else 'workspace_metadata.value < excluded.value'
            )
            connection.execute(
                sa.text(f"""
                INSERT INTO workspace_metadata (workspace_uuid, key, value)
                VALUES (:workspace, 'plugins.idle.last_inbound_at', :value)
                ON CONFLICT (workspace_uuid, key) DO UPDATE SET value = excluded.value WHERE {newer}
            """),
                activity,
            )

    if not inspector.has_table('workspaces') or 'plugin_activity_observed_since' not in {
        column['name'] for column in inspector.get_columns('workspaces')
    }:
        return
    first_by_instance = {}
    for workspace, instance in connection.execute(sa.text('SELECT uuid, instance_uuid FROM workspaces')):
        if workspace in first_by_workspace:
            day = first_by_workspace[workspace]
            first_by_instance[instance] = min(day, first_by_instance.get(instance, day))
    if first_by_instance:
        connection.execute(
            sa.text(
                'UPDATE workspaces SET plugin_activity_observed_since = :start WHERE instance_uuid = :instance'
            ).bindparams(sa.bindparam('start', type_=sa.DateTime())),
            [
                {'instance': instance, 'start': datetime.combine(day, time.min)}
                for instance, day in first_by_instance.items()
            ],
        )
    connection.execute(
        sa.text(
            'UPDATE workspaces SET plugin_activity_observed_since = :now WHERE plugin_activity_observed_since IS NULL'
        ).bindparams(sa.bindparam('now', type_=sa.DateTime())),
        {'now': now},
    )


def upgrade():
    migration = import_module('langbot.pkg.persistence.alembic.versions.0046_execution_lease_scopes')
    connection = op.get_bind()
    with migration._suspend_forced_rls(connection, TABLES):
        backfill(connection)


def downgrade():
    """Retain activity: backfilled and live timestamps share the same key."""
