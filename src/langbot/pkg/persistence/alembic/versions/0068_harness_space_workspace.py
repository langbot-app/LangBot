"""Separate Space authorization from Harness management ownership."""

import sqlalchemy as sa
from alembic import op

revision = '0068_harness_space_workspace'
down_revision = '0067_harness_space_attempts'
branch_labels = None
depends_on = None

_TABLES = ('harness_registration_links', 'harness_bindings')
_COLUMN = 'space_workspace_uuid'


def upgrade():
    for table in _TABLES:
        if _COLUMN not in {column['name'] for column in sa.inspect(op.get_bind()).get_columns(table)}:
            op.add_column(table, sa.Column(_COLUMN, sa.String(36)))
    # Only historical Cloud Space enrollments used this issuer as an authorization selector.
    op.execute(
        sa.text("""
        UPDATE harness_registration_links SET space_workspace_uuid = issuer_workspace_uuid
        WHERE preferred_auth = 'cloud_space' AND space_workspace_uuid IS NULL
    """)
    )
    op.execute(
        sa.text("""
        UPDATE harness_bindings SET space_workspace_uuid = issuer_workspace_uuid
        WHERE space_workspace_uuid IS NULL AND EXISTS (
            SELECT 1 FROM harness_registration_links AS link
            WHERE link.id = harness_bindings.id AND link.instance_uuid = harness_bindings.instance_uuid
              AND link.preferred_auth = 'cloud_space' AND link.space_workspace_uuid = harness_bindings.issuer_workspace_uuid
        )
    """)
    )


def downgrade():
    for table in reversed(_TABLES):
        with op.batch_alter_table(table) as batch:
            batch.drop_column(_COLUMN)
