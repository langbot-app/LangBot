"""Remove model flags. Downgrade restores the column, never its old contents."""

from alembic import op
import sqlalchemy as sa

revision = '0082_drop_model_abilities'
down_revision = '0081_editor_revisions'
branch_labels = None
depends_on = None


def _model_columns():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('llm_models'):
        return {col['name'] for col in inspector.get_columns('llm_models')}
    return set()


def upgrade() -> None:
    if 'abilities' in _model_columns():
        with op.batch_alter_table('llm_models') as batch:
            batch.drop_column('abilities')


def downgrade() -> None:
    columns = _model_columns()
    if columns and 'abilities' not in columns:
        op.add_column('llm_models', sa.Column('abilities', sa.JSON(), nullable=False, server_default=sa.text("'[]'")))
        with op.batch_alter_table('llm_models') as batch:
            batch.alter_column('abilities', existing_type=sa.JSON(), existing_nullable=False, server_default=None)
