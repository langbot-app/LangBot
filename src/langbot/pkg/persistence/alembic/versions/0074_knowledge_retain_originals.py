"""Opt in to retaining future uploads without changing existing files."""

from alembic import op
import sqlalchemy as sa

revision = '0074_knowledge_retain_originals'
down_revision = '0073_merge_plugin_knowledge'
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('knowledge_bases') and 'retain_originals' not in {
        column['name'] for column in inspector.get_columns('knowledge_bases')
    }:
        op.add_column(
            'knowledge_bases', sa.Column('retain_originals', sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('knowledge_bases') and 'retain_originals' in {
        column['name'] for column in inspector.get_columns('knowledge_bases')
    }:
        op.drop_column('knowledge_bases', 'retain_originals')
