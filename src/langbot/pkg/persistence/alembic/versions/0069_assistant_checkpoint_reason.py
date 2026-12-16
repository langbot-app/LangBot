"""Persist the reason for a checkpoint pause."""

from alembic import op
import sqlalchemy as sa

revision = '0069_assistant_checkpoint_reason'
down_revision = '0068_assistant_approval_mode'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    if 'assistant_conversations' not in sa.inspect(conn).get_table_names():
        return
    columns = {column['name'] for column in sa.inspect(conn).get_columns('assistant_conversations')}
    if 'checkpoint_reason' not in columns:
        op.add_column('assistant_conversations', sa.Column('checkpoint_reason', sa.String(40), nullable=True))


def downgrade() -> None:
    conn = op.get_bind()
    if 'assistant_conversations' not in sa.inspect(conn).get_table_names():
        return
    columns = {column['name'] for column in sa.inspect(conn).get_columns('assistant_conversations')}
    if 'checkpoint_reason' in columns:
        op.drop_column('assistant_conversations', 'checkpoint_reason')
