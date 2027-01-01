"""Keep private Agent request identities on their workflow steps."""

import sqlalchemy as sa
from alembic import op

revision = '0082_workflow_agent_dispatch'
down_revision = '0081_editor_revisions'
branch_labels = None
depends_on = None


def _columns():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('workflow_execution_steps'):
        return {column['name'] for column in inspector.get_columns('workflow_execution_steps')}
    return set()


def upgrade():
    columns = _columns()
    if columns and 'agent_dispatch' not in columns:
        op.add_column('workflow_execution_steps', sa.Column('agent_dispatch', sa.JSON()))


def downgrade():
    if 'agent_dispatch' in _columns():
        op.drop_column('workflow_execution_steps', 'agent_dispatch')
