"""Workflow version history and Workspace data tables for workflows."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '0065_workflow_versions_tables'
down_revision = '0064_assistant_turns'
branch_labels = None
depends_on = None

TABLES = ('workflow_versions', 'workflow_tables', 'workflow_table_rows')


def _workspace_fk():
    return sa.Column(
        'workspace_uuid', sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), nullable=False
    )


def upgrade() -> None:
    conn = op.get_bind()
    existing = set(sa.inspect(conn).get_table_names())
    if not {'workspaces', 'workflows'} <= existing:
        # Partial schemas in upgrade tests; create_all builds the tables with the rest.
        return
    if 'workflow_versions' not in existing:
        op.create_table(
            'workflow_versions',
            sa.Column('uuid', sa.String(36), primary_key=True),
            _workspace_fk(),
            sa.Column(
                'workflow_uuid',
                sa.String(255),
                sa.ForeignKey('workflows.uuid', ondelete='CASCADE'),
                nullable=False,
            ),
            sa.Column('version', sa.Integer, nullable=False),
            sa.Column('name', sa.String(255), nullable=False),
            sa.Column('graph', sa.JSON, nullable=False),
            sa.Column('timezone', sa.String(100), nullable=False, server_default='UTC'),
            sa.Column('saved_by', sa.String(255)),
            sa.Column('note', sa.String(255)),
            sa.Column('created_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint('workflow_uuid', 'version'),
        )
        op.create_index('ix_workflow_versions_workspace_uuid', 'workflow_versions', ['workspace_uuid'])
        op.create_index('ix_workflow_versions_workflow_uuid', 'workflow_versions', ['workflow_uuid'])
    if 'workflow_tables' not in existing:
        op.create_table(
            'workflow_tables',
            sa.Column('uuid', sa.String(36), primary_key=True),
            _workspace_fk(),
            sa.Column('name', sa.String(255), nullable=False),
            sa.Column('description', sa.Text),
            sa.Column('columns', sa.JSON, nullable=False),
            sa.Column('created_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
        )
        op.create_index('ix_workflow_tables_workspace_uuid', 'workflow_tables', ['workspace_uuid'])
    if 'workflow_table_rows' not in existing:
        op.create_table(
            'workflow_table_rows',
            sa.Column('uuid', sa.String(36), primary_key=True),
            _workspace_fk(),
            sa.Column(
                'table_uuid',
                sa.String(36),
                sa.ForeignKey('workflow_tables.uuid', ondelete='CASCADE'),
                nullable=False,
            ),
            sa.Column('data', sa.Text, nullable=False),
            sa.Column('created_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
        )
        op.create_index('ix_workflow_table_rows_workspace_uuid', 'workflow_table_rows', ['workspace_uuid'])
        op.create_index('ix_workflow_table_rows_table_uuid', 'workflow_table_rows', ['table_uuid'])
    if conn.dialect.name == 'postgresql':
        for table in TABLES:
            op.execute(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')
            op.execute(f'ALTER TABLE {table} FORCE ROW LEVEL SECURITY')
            op.execute(f'DROP POLICY IF EXISTS langbot_workspace_isolation ON {table}')
            op.execute(f"""CREATE POLICY langbot_workspace_isolation ON {table}
                USING (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))
                WITH CHECK (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))""")


def downgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    for table in reversed(TABLES):
        if table in existing:
            op.drop_table(table)
