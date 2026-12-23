"""Durable progress and worker fencing for knowledge-base vector index changes."""

from alembic import op
import sqlalchemy as sa

revision = '0078_knowledge_vector_index'
down_revision = '0077_knowledge_file_versions'
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('knowledge_bases'):
        columns = {c['name'] for c in inspector.get_columns('knowledge_bases')}
        if 'vector_operation' not in columns:
            op.add_column('knowledge_bases', sa.Column('vector_operation', sa.String(36)))
        if 'vector_index_state' not in columns:
            op.add_column('knowledge_bases', sa.Column('vector_index_state', sa.JSON))


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table('knowledge_bases'):
        return
    columns = {c['name'] for c in inspector.get_columns('knowledge_bases')}
    if conn.dialect.name == 'postgresql':
        # Check every Workspace or let PostgreSQL reject a restricted migration.
        op.execute('SET LOCAL row_security = off')
    if 'vector_operation' in columns:
        if conn.execute(sa.text('SELECT 1 FROM knowledge_bases WHERE vector_operation IS NOT NULL LIMIT 1')).first():
            raise RuntimeError('Finish the active vector index operation before downgrade')
    if 'retrieval_mode' in columns:
        # Pre-0078 readers cannot hydrate metadata-only vectors from the SQL text store.
        if conn.execute(sa.text("SELECT 1 FROM knowledge_bases WHERE retrieval_mode = 'hybrid' LIMIT 1")).first():
            raise RuntimeError('Disable dual vector indexes before downgrade')
    for column in ('vector_operation', 'vector_index_state'):
        if column in columns:
            op.drop_column('knowledge_bases', column)
