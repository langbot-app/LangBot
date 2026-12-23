import sqlalchemy as sa
from alembic import op

revision = '0068_session_push_webhooks'
down_revision = '0067_remove_think_runner_only'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    tables = set(sa.inspect(conn).get_table_names())
    if not {'bots', 'workspaces'} <= tables:
        return
    if 'session_push_webhooks' not in tables:
        op.create_table(
            'session_push_webhooks',
            sa.Column('uuid', sa.String(36), primary_key=True),
            sa.Column(
                'workspace_uuid', sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), nullable=False
            ),
            sa.Column('bot_uuid', sa.String(255), nullable=False),
            sa.Column('target_type', sa.String(16), nullable=False),
            sa.Column('target_id', sa.String(255), nullable=False),
            sa.Column('session_id', sa.Text),
            sa.Column('name', sa.String(255), nullable=False),
            sa.Column('token', sa.String(96), nullable=False),
            sa.Column('secret', sa.String(64)),
            sa.Column('keywords', sa.JSON, nullable=False),
            sa.Column('enabled', sa.Boolean, nullable=False),
            sa.Column('last_used_at', sa.DateTime),
            sa.Column('last_error', sa.Text),
            sa.Column('created_by', sa.String(255)),
            sa.Column('created_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(
                ['workspace_uuid', 'bot_uuid'], ['bots.workspace_uuid', 'bots.uuid'], ondelete='CASCADE'
            ),
        )
        op.create_index('ix_session_push_webhooks_token', 'session_push_webhooks', ['token'], unique=True)
        op.create_index('ix_session_push_workspace_bot', 'session_push_webhooks', ['workspace_uuid', 'bot_uuid'])
    if conn.dialect.name == 'postgresql':
        op.execute('ALTER TABLE session_push_webhooks ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE session_push_webhooks FORCE ROW LEVEL SECURITY')
        op.execute('DROP POLICY IF EXISTS langbot_workspace_isolation ON session_push_webhooks')
        op.execute("""CREATE POLICY langbot_workspace_isolation ON session_push_webhooks
            USING (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))
            WITH CHECK (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))""")
        op.execute('DROP POLICY IF EXISTS langbot_push_token_read ON session_push_webhooks')
        op.execute("""CREATE POLICY langbot_push_token_read ON session_push_webhooks FOR SELECT
            USING (token::text = NULLIF(current_setting('langbot.push_token', true), ''))""")


def downgrade():
    if sa.inspect(op.get_bind()).has_table('session_push_webhooks'):
        op.drop_table('session_push_webhooks')
