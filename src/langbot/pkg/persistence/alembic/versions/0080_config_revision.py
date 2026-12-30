"""Version bot and pipeline form submissions independently of timestamp precision."""

from alembic import op
import sqlalchemy as sa

revision = '0080_config_revision'
down_revision = '0079_knowledge_retain_originals'
branch_labels = None
depends_on = None
_COLUMNS = (
    ('bots', 'config_revision'),
    ('legacy_pipelines', 'config_revision'),
    ('legacy_pipelines', 'extensions_revision'),
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table, column in _COLUMNS:
        if inspector.has_table(table) and column not in {c['name'] for c in inspector.get_columns(table)}:
            op.add_column(table, sa.Column(column, sa.String(32), nullable=False, server_default='0'))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table, column in reversed(_COLUMNS):
        if inspector.has_table(table) and column in {c['name'] for c in inspector.get_columns(table)}:
            op.drop_column(table, column)
