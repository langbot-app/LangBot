"""Retain complete Markdown revisions separately from original uploads and search indexes."""

from alembic import op
import sqlalchemy as sa

revision = '0071_knowledge_file_versions'
down_revision = '0070_knowledge_file_names'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table('knowledge_base_files'):
        return
    columns = {column['name'] for column in inspector.get_columns('knowledge_base_files')}
    if 'index_generation' not in columns:
        op.add_column('knowledge_base_files', sa.Column('index_generation', sa.String(128)))
    if 'document_version' not in columns:
        op.add_column(
            'knowledge_base_files', sa.Column('document_version', sa.Integer, nullable=False, server_default='0')
        )
    if not inspector.has_table('knowledge_file_versions'):
        op.create_table(
            'knowledge_file_versions',
            sa.Column('workspace_uuid', sa.String(36), primary_key=True),
            sa.Column('file_id', sa.String(255), primary_key=True),
            sa.Column('version', sa.Integer, primary_key=True),
            sa.Column('markdown', sa.Text, nullable=False),
            sa.Column('created_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(
                ['workspace_uuid', 'file_id'],
                ['knowledge_base_files.workspace_uuid', 'knowledge_base_files.uuid'],
                ondelete='CASCADE',
            ),
        )
    if conn.dialect.name == 'postgresql':
        op.execute('ALTER TABLE knowledge_file_versions ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE knowledge_file_versions FORCE ROW LEVEL SECURITY')
        op.execute('DROP POLICY IF EXISTS langbot_workspace_isolation ON knowledge_file_versions')
        op.execute("""CREATE POLICY langbot_workspace_isolation ON knowledge_file_versions
            USING (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))
            WITH CHECK (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))""")


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if inspector.has_table('knowledge_file_versions'):
        if conn.dialect.name == 'postgresql':
            op.execute('SET LOCAL row_security = off')
        if conn.execute(sa.text('SELECT 1 FROM knowledge_file_versions LIMIT 1')).first():
            raise RuntimeError('Export and remove versioned knowledge documents before downgrade')
        op.drop_table('knowledge_file_versions')
    if inspector.has_table('knowledge_base_files'):
        columns = {column['name'] for column in inspector.get_columns('knowledge_base_files')}
        for column in ('index_generation', 'document_version'):
            if column in columns:
                op.drop_column('knowledge_base_files', column)
