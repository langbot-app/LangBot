"""Track which LINE bots were upgraded in place."""

import sqlalchemy as sa
from alembic import op

revision = '0080_line_legacy_upgrade'
down_revision = '0079_knowledge_retain_originals'
branch_labels = None
depends_on = None


def _bot_columns():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table('bots'):
        return set()
    return {column['name'] for column in inspector.get_columns('bots')}


def upgrade():
    columns = _bot_columns()
    if columns and 'line_legacy_upgraded' not in columns:
        op.add_column('bots', sa.Column('line_legacy_upgraded', sa.Boolean, nullable=False, server_default=sa.false()))


def downgrade():
    if 'line_legacy_upgraded' in _bot_columns():
        op.drop_column('bots', 'line_legacy_upgraded')
