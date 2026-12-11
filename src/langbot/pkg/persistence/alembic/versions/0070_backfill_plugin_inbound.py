from datetime import datetime, timezone
from importlib import import_module

from alembic import op
import sqlalchemy as sa

revision = '0070_backfill_plugin_inbound'
down_revision = '0069_plugin_tombstone'
branch_labels = None
depends_on = None


def backfill(connection):
    inspector = sa.inspect(connection)
    if not all(inspector.has_table(table) for table in ('workspace_metadata', 'workspace_message_usage_daily')):
        return
    if (
        connection.execute(
            sa.text('SELECT 1 FROM workspace_message_usage_daily WHERE message_count > 0 LIMIT 1')
        ).first()
        is None
    ):
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    connection.execute(
        sa.text("""
        INSERT INTO workspace_metadata (workspace_uuid, key, value)
        SELECT workspace_uuid, 'plugins.idle.last_inbound_at',
               CASE WHEN CAST(MAX(usage_date) AS TEXT) >= :today THEN :now
                    ELSE CAST(MAX(usage_date) AS TEXT) || 'T23:59:59.999999' END
        FROM workspace_message_usage_daily
        WHERE message_count > 0
        GROUP BY workspace_uuid
        ON CONFLICT (workspace_uuid, key) DO UPDATE SET value = excluded.value
        WHERE substr(workspace_metadata.value, 1, 10) < substr(excluded.value, 1, 10)
    """),
        {'today': now.date().isoformat(), 'now': now.isoformat()},
    )


def upgrade():
    connection = op.get_bind()
    migration = import_module('langbot.pkg.persistence.alembic.versions.0046_execution_lease_scopes')
    with migration._suspend_forced_rls(connection, ('workspace_metadata', 'workspace_message_usage_daily')):
        backfill(connection)


def downgrade():
    """Retain activity: backfilled and live timestamps share the same key."""
