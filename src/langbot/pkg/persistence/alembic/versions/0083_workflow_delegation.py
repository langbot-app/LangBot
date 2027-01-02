"""Bind saved workflow approvals and lease only resumable executions."""

from alembic import op
import sqlalchemy as sa

revision = '0083_workflow_delegation'
down_revision = '0082_runtime_pairing'
branch_labels = None
depends_on = None

COLUMNS = {
    'workflows': {'delegation_approval': sa.JSON()},
    'workflow_executions': {'continuation': sa.JSON(), 'lease_token': sa.String(32), 'lease_until': sa.DateTime()},
}


def _alter(remove):
    inspector = sa.inspect(op.get_bind())
    for table, additions in COLUMNS.items():
        if not inspector.has_table(table):
            continue
        existing = {col['name'] for col in inspector.get_columns(table)}
        index = 'ix_workflow_resume'
        execution = table == 'workflow_executions'
        indexed = any(idx['name'] == index for idx in inspector.get_indexes(table))
        if execution and remove and indexed:
            op.drop_index(index, table_name=table)
        for name, kind in additions.items():
            if remove and name in existing:
                op.drop_column(table, name)
            if not remove and name not in existing:
                op.add_column(table, sa.Column(name, kind, nullable=True))
        if execution and not remove and not indexed and {'workspace_uuid', 'status'} <= existing:
            op.create_index(index, table, ['workspace_uuid', 'status', 'lease_until'])


def upgrade():
    _alter(False)


def downgrade():
    _alter(True)
