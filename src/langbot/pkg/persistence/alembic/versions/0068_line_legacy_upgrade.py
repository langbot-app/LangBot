"""Track which LINE bots were upgraded in place."""

import sqlalchemy as sa
from alembic import op

revision = '0068_line_legacy_upgrade'
down_revision = '0067_remove_think_runner_only'
branch_labels = None
depends_on = None


def _has_upgrade_marker():
    return any(column['name'] == 'line_legacy_upgraded' for column in sa.inspect(op.get_bind()).get_columns('bots'))


def upgrade():
    if not _has_upgrade_marker():
        op.add_column('bots', sa.Column('line_legacy_upgraded', sa.Boolean, nullable=False, server_default=sa.false()))


def downgrade():
    if _has_upgrade_marker():
        op.drop_column('bots', 'line_legacy_upgraded')
