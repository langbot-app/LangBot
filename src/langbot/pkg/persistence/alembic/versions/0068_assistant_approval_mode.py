"""Persist workspace assistant approval modes and checkpoint plans."""

from alembic import op
import sqlalchemy as sa

revision = '0068_assistant_approval_mode'
down_revision = '0067_remove_think_runner_only'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    if 'assistant_conversations' not in sa.inspect(conn).get_table_names():
        return
    columns = {column['name'] for column in sa.inspect(conn).get_columns('assistant_conversations')}
    if 'approval_mode' not in columns:
        op.add_column(
            'assistant_conversations',
            sa.Column('approval_mode', sa.String(20), nullable=False, server_default='pre_approval'),
        )
    if 'checkpoint_plan' not in columns:
        op.add_column('assistant_conversations', sa.Column('checkpoint_plan', sa.JSON(), nullable=True))


def downgrade() -> None:
    conn = op.get_bind()
    if 'assistant_conversations' not in sa.inspect(conn).get_table_names():
        return
    columns = {column['name'] for column in sa.inspect(conn).get_columns('assistant_conversations')}
    if 'checkpoint_plan' in columns:
        op.drop_column('assistant_conversations', 'checkpoint_plan')
    if 'approval_mode' in columns:
        op.drop_column('assistant_conversations', 'approval_mode')
