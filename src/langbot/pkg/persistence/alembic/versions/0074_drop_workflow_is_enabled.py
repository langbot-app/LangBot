"""Drop the workflow on/off flag: a workflow runs when it is bound or its start is due."""

import sqlalchemy as sa
from alembic import op

revision = '0074_drop_workflow_is_enabled'
down_revision = '0073_message_conversion'
branch_labels = None
depends_on = None


def _columns():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('workflows'):
        return {column['name'] for column in inspector.get_columns('workflows')}
    return set()


def upgrade():
    if 'is_enabled' in _columns():
        with op.batch_alter_table('workflows') as batch:
            batch.drop_column('is_enabled')


def downgrade():
    columns = _columns()
    if columns and 'is_enabled' not in columns:
        op.add_column('workflows', sa.Column('is_enabled', sa.Boolean, nullable=False, server_default=sa.true()))
