"""Keep knowledge file display names separate from original and historical storage identifiers."""

from alembic import op
import sqlalchemy as sa

revision = '0070_knowledge_file_names'
down_revision = '0069_knowledge_full_text'
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('knowledge_base_files') and 'display_name' not in {
        column['name'] for column in inspector.get_columns('knowledge_base_files')
    }:
        op.add_column('knowledge_base_files', sa.Column('display_name', sa.String(255), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('knowledge_base_files') and 'display_name' in {
        column['name'] for column in inspector.get_columns('knowledge_base_files')
    }:
        op.drop_column('knowledge_base_files', 'display_name')
