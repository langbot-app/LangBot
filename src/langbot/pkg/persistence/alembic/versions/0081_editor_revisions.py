"""Keep editor revisions separate from timestamps and workflow history."""

from alembic import op
import sqlalchemy as sa

revision = '0081_editor_revisions'
down_revision = '0080_config_revision'
branch_labels = None
depends_on = None
_TABLES = ('model_providers', 'knowledge_bases', 'workflows')


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in _TABLES:
        if inspector.has_table(table) and 'config_revision' not in {c['name'] for c in inspector.get_columns(table)}:
            op.add_column(table, sa.Column('config_revision', sa.String(32), nullable=False, server_default='0'))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in reversed(_TABLES):
        if inspector.has_table(table) and 'config_revision' in {c['name'] for c in inspector.get_columns(table)}:
            op.drop_column(table, 'config_revision')
