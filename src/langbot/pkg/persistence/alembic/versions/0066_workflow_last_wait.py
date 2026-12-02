"""Track the start of the most recent wait of a running workflow."""

import sqlalchemy as sa
from alembic import op

revision = '0066_workflow_last_wait'
down_revision = '0065_workflow_versions_tables'
branch_labels = None
depends_on = None


def _columns():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('workflow_executions'):
        return {column['name'] for column in inspector.get_columns('workflow_executions')}
    return set()


def upgrade():
    columns = _columns()
    if columns and 'last_wait_at' not in columns:
        op.add_column('workflow_executions', sa.Column('last_wait_at', sa.DateTime))


def downgrade():
    if 'last_wait_at' in _columns():
        op.drop_column('workflow_executions', 'last_wait_at')
