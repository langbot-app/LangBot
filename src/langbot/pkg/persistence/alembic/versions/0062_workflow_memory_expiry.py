"""Let remembered workflow values expire."""

import sqlalchemy as sa
from alembic import op

revision = '0062_workflow_memory_expiry'
down_revision = '0061_workflow_tables'
branch_labels = None
depends_on = None


def _columns():
    inspector = sa.inspect(op.get_bind())
    if 'workflow_memory' not in inspector.get_table_names():
        return None
    return {column['name'] for column in inspector.get_columns('workflow_memory')}


def upgrade() -> None:
    columns = _columns()
    if columns is not None and 'expires_at' not in columns:
        op.add_column('workflow_memory', sa.Column('expires_at', sa.DateTime()))


def downgrade() -> None:
    columns = _columns()
    if columns is not None and 'expires_at' in columns:
        op.drop_column('workflow_memory', 'expires_at')
