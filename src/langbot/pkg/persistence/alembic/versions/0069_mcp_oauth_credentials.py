"""Add encrypted OAuth credentials for remote MCP servers.

Revision ID: 0069_mcp_oauth_credentials
Revises: 0068_session_push_webhooks
"""

import sqlalchemy as sa
from alembic import op

revision = '0069_mcp_oauth_credentials'
down_revision = '0068_session_push_webhooks'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    tables = set(sa.inspect(conn).get_table_names())
    if not {'mcp_servers', 'workspaces'} <= tables:
        return
    if 'mcp_oauth_credentials' not in tables:
        op.create_table(
            'mcp_oauth_credentials',
            sa.Column(
                'server_uuid',
                sa.String(255),
                sa.ForeignKey('mcp_servers.uuid', ondelete='CASCADE'),
                primary_key=True,
            ),
            sa.Column(
                'workspace_uuid',
                sa.String(36),
                sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'),
                nullable=False,
            ),
            sa.Column('payload', sa.Text(), nullable=False),
            sa.Column('key_version', sa.Integer(), nullable=False, server_default='1'),
            sa.Column('version', sa.Integer(), nullable=False, server_default='1'),
            sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index('ix_mcp_oauth_credentials_workspace', 'mcp_oauth_credentials', ['workspace_uuid'])
    if conn.dialect.name == 'postgresql':
        op.execute('ALTER TABLE mcp_oauth_credentials ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE mcp_oauth_credentials FORCE ROW LEVEL SECURITY')
        op.execute('DROP POLICY IF EXISTS langbot_workspace_isolation ON mcp_oauth_credentials')
        expression = "workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), '')"
        op.execute(
            f'CREATE POLICY langbot_workspace_isolation ON mcp_oauth_credentials '
            f'FOR ALL USING ({expression}) WITH CHECK ({expression})'
        )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table('mcp_oauth_credentials'):
        op.drop_table('mcp_oauth_credentials')
