from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = '0069_plugin_tombstone'
down_revision = '0068_session_push_webhooks'
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('workspaces'):
        existing = {column['name'] for column in inspector.get_columns('workspaces')}
        for name in ('plugin_member_active_at', 'plugin_tombstone_notice_at'):
            if name not in existing:
                baseline = (
                    datetime.now(timezone.utc).replace(tzinfo=None).isoformat(' ')
                    if name == 'plugin_member_active_at'
                    else None
                )
                op.add_column('workspaces', sa.Column(name, sa.DateTime, server_default=baseline))
    if not inspector.has_table('plugin_settings'):
        return
    existing = {column['name'] for column in inspector.get_columns('plugin_settings')}
    for column in (
        sa.Column('tombstoned_at', sa.DateTime),
        sa.Column('tombstone_reason', sa.String(64)),
        sa.Column('tombstone_idle_days', sa.Integer),
    ):
        if column.name not in existing:
            op.add_column('plugin_settings', column)


def downgrade():
    for name in ('plugin_member_active_at', 'plugin_tombstone_notice_at'):
        op.drop_column('workspaces', name)
    for name in ('tombstone_idle_days', 'tombstone_reason', 'tombstoned_at'):
        op.drop_column('plugin_settings', name)
