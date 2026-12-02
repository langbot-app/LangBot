"""Add per-turn records of the workspace assistant."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = '0064_assistant_turns'
down_revision = '0063_scheduled_tasks'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    existing = set(sa.inspect(conn).get_table_names())
    if not {'workspaces', 'users', 'assistant_conversations'} <= existing:
        # Partial schemas in upgrade tests; create_all builds the table with the rest.
        return
    if 'assistant_turns' not in existing:
        op.create_table(
            'assistant_turns',
            sa.Column('uuid', sa.String(36), primary_key=True),
            sa.Column(
                'workspace_uuid', sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), nullable=False
            ),
            sa.Column('account_uuid', sa.String(36), sa.ForeignKey('users.uuid', ondelete='CASCADE'), nullable=False),
            sa.Column(
                'conversation_uuid',
                sa.String(36),
                sa.ForeignKey('assistant_conversations.uuid', ondelete='CASCADE'),
                nullable=False,
            ),
            sa.Column('revision', sa.Integer, nullable=False),
            sa.Column('kind', sa.String(20), nullable=False),
            sa.Column('started_at', sa.DateTime, nullable=False),
            sa.Column('ended_at', sa.DateTime, nullable=False),
            sa.Column('status', sa.String(20), nullable=False),
            sa.Column('error', sa.String(64)),
            sa.Column('model_uuid', sa.String(36)),
            sa.Column('model_name', sa.String(255)),
            sa.Column('prompt_version', sa.String(16)),
            sa.Column('tools_version', sa.String(16)),
            sa.Column('input_tokens', sa.Integer, nullable=False, server_default='0'),
            sa.Column('output_tokens', sa.Integer, nullable=False, server_default='0'),
            sa.Column('steps', sa.JSON, nullable=False),
            sa.Column('messages', sa.JSON, nullable=False),
            sa.Column('feedback', sa.String(10)),
            sa.Column('feedback_note', sa.Text),
            sa.Column('feedback_at', sa.DateTime),
        )
        op.create_index('ix_assistant_turns_workspace_started', 'assistant_turns', ['workspace_uuid', 'started_at'])
        op.create_index('ix_assistant_turns_conversation', 'assistant_turns', ['conversation_uuid'])
    if conn.dialect.name == 'postgresql':
        op.execute('ALTER TABLE assistant_turns ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE assistant_turns FORCE ROW LEVEL SECURITY')
        op.execute('DROP POLICY IF EXISTS langbot_workspace_isolation ON assistant_turns')
        op.execute("""CREATE POLICY langbot_workspace_isolation ON assistant_turns
            USING (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))
            WITH CHECK (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))""")


def downgrade() -> None:
    if 'assistant_turns' in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table('assistant_turns')
