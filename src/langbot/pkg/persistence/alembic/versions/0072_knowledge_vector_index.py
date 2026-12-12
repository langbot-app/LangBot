"""Durable progress and worker fencing for knowledge-base vector index changes."""

from alembic import op
import sqlalchemy as sa

revision = '0072_knowledge_vector_index'
down_revision = '0071_knowledge_file_versions'
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('knowledge_bases'):
        columns = {c['name'] for c in inspector.get_columns('knowledge_bases')}
        if 'vector_operation' not in columns:
            op.add_column('knowledge_bases', sa.Column('vector_operation', sa.String(36)))
        if 'vector_index_state' not in columns:
            op.add_column('knowledge_bases', sa.Column('vector_index_state', sa.JSON))


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('knowledge_bases'):
        columns = {c['name'] for c in inspector.get_columns('knowledge_bases')}
        if 'vector_operation' in columns:
            if (
                op.get_bind()
                .execute(sa.text('SELECT 1 FROM knowledge_bases WHERE vector_operation IS NOT NULL LIMIT 1'))
                .first()
            ):
                raise RuntimeError('Finish the active vector index operation before downgrade')
            op.drop_column('knowledge_bases', 'vector_operation')
        if 'vector_index_state' in columns:
            op.drop_column('knowledge_bases', 'vector_index_state')
