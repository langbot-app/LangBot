"""Add the durable scheduled-task ledger and dispatch index."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = '0063_scheduled_tasks'
down_revision = '0062_workflow_memory_expiry'
branch_labels = None
depends_on = None


TENANT_TABLES = (
    'scheduled_tasks',
    'scheduled_task_runs',
    'scheduled_task_run_targets',
    'scheduled_workspace_counters',
)


def _create_tables() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = set(inspector.get_table_names())
    if 'workspaces' not in existing:
        return
    if 'scheduled_tasks' not in existing:
        op.create_table(
            'scheduled_tasks',
            sa.Column('uuid', sa.String(36), primary_key=True),
            sa.Column(
                'workspace_uuid', sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), nullable=False
            ),
            sa.Column('owner_type', sa.String(16), nullable=False),
            sa.Column('owner_ref', sa.String(255)),
            sa.Column('owner_plugin_id', sa.String(255)),
            sa.Column('owner_key', sa.String(128)),
            sa.Column('source_revision', sa.Integer),
            sa.Column('name', sa.String(255), nullable=False),
            sa.Column('description', sa.Text, nullable=False, server_default=''),
            sa.Column('enabled', sa.Boolean, nullable=False, server_default=sa.true()),
            sa.Column('manual_paused', sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column('status', sa.String(24), nullable=False, server_default='active'),
            sa.Column('archive_reason', sa.String(64)),
            sa.Column('user_overridden_schedule', sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column('schedule_type', sa.String(16), nullable=False),
            sa.Column('cron_expression', sa.String(128)),
            sa.Column('interval_seconds', sa.Integer),
            sa.Column('run_at', sa.DateTime),
            sa.Column('timezone', sa.String(64), nullable=False, server_default='UTC'),
            sa.Column('timezone_rule_version', sa.String(32)),
            sa.Column('calendar_ref', sa.String(64)),
            sa.Column('jitter_seconds', sa.Integer, nullable=False, server_default='0'),
            sa.Column('remaining_runs', sa.Integer),
            sa.Column('misfire_policy', sa.String(16), nullable=False, server_default='skip'),
            sa.Column('concurrency_policy', sa.String(16), nullable=False, server_default='forbid'),
            sa.Column('timeout_seconds', sa.Integer, nullable=False, server_default='300'),
            sa.Column('retry_policy_json', sa.JSON, nullable=False, server_default=sa.text('\'{"max_attempts": 0}\'')),
            sa.Column('circuit_state', sa.String(16), nullable=False, server_default='closed'),
            sa.Column('consecutive_failures', sa.Integer, nullable=False, server_default='0'),
            sa.Column('circuit_open_until', sa.DateTime),
            sa.Column('action_type', sa.String(24), nullable=False),
            sa.Column('action_spec_json', sa.JSON, nullable=False),
            sa.Column('schedule_version', sa.Integer, nullable=False, server_default='1'),
            sa.Column('next_run_at', sa.DateTime),
            sa.Column('last_run_at', sa.DateTime),
            sa.Column('last_run_status', sa.String(24)),
            sa.Column('recent_runs_json', sa.JSON, nullable=False, server_default='[]'),
            sa.Column('created_by', sa.String(255)),
            sa.Column('created_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.Column('archived_at', sa.DateTime),
            sa.UniqueConstraint(
                'workspace_uuid', 'owner_type', 'owner_ref', 'owner_key', name='uq_scheduled_task_owner_key'
            ),
        )
        op.create_index(
            'ix_scheduled_tasks_workspace_status_updated', 'scheduled_tasks', ['workspace_uuid', 'status', 'updated_at']
        )
        op.create_index(
            'ix_scheduled_tasks_workspace_owner', 'scheduled_tasks', ['workspace_uuid', 'owner_type', 'owner_ref']
        )
        op.create_index('ix_scheduled_tasks_next_run_at', 'scheduled_tasks', ['next_run_at'])
    if 'scheduled_task_runs' not in existing:
        op.create_table(
            'scheduled_task_runs',
            sa.Column('uuid', sa.String(36), primary_key=True),
            sa.Column(
                'workspace_uuid', sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), nullable=False
            ),
            sa.Column(
                'task_uuid', sa.String(36), sa.ForeignKey('scheduled_tasks.uuid', ondelete='CASCADE'), nullable=False
            ),
            sa.Column('occurrence_key', sa.String(128), nullable=False),
            sa.Column('trigger_source', sa.String(16), nullable=False),
            sa.Column('scheduled_for', sa.DateTime, nullable=False),
            sa.Column('started_at', sa.DateTime),
            sa.Column('finished_at', sa.DateTime),
            sa.Column('status', sa.String(24), nullable=False),
            sa.Column('error_bucket', sa.String(32)),
            sa.Column('status_reason', sa.String(64)),
            sa.Column('attempt', sa.Integer, nullable=False, server_default='1'),
            sa.Column('execution_owner_id', sa.String(36)),
            sa.Column('execution_lease_expires_at', sa.DateTime),
            sa.Column('origin_schedule_task_uuid', sa.String(36)),
            sa.Column('trigger_depth', sa.Integer, nullable=False, server_default='0'),
            sa.Column('agent_run_id', sa.String(64)),
            sa.Column('monitoring_message_id', sa.String(64)),
            sa.Column('result_summary', sa.Text),
            sa.Column('error_code', sa.String(64)),
            sa.Column('error_message', sa.Text),
            sa.Column('created_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint('task_uuid', 'occurrence_key', name='uq_scheduled_run_occurrence'),
        )
        op.create_index(
            'ix_scheduled_runs_workspace_task_created',
            'scheduled_task_runs',
            ['workspace_uuid', 'task_uuid', 'created_at'],
        )
        op.create_index(
            'ix_scheduled_runs_workspace_status_lease',
            'scheduled_task_runs',
            ['workspace_uuid', 'status', 'execution_lease_expires_at'],
        )
        op.create_index('ix_scheduled_task_runs_execution_owner_id', 'scheduled_task_runs', ['execution_owner_id'])
        op.create_index(
            'ix_scheduled_task_runs_execution_lease_expires_at', 'scheduled_task_runs', ['execution_lease_expires_at']
        )
    if 'scheduled_task_run_targets' not in existing:
        op.create_table(
            'scheduled_task_run_targets',
            sa.Column('uuid', sa.String(36), primary_key=True),
            sa.Column(
                'workspace_uuid', sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), nullable=False
            ),
            sa.Column(
                'run_uuid', sa.String(36), sa.ForeignKey('scheduled_task_runs.uuid', ondelete='CASCADE'), nullable=False
            ),
            sa.Column('target_index', sa.Integer, nullable=False),
            sa.Column('target_type', sa.String(32)),
            sa.Column('target_id', sa.String(255)),
            sa.Column('status', sa.String(24)),
            sa.Column('workflow_execution_id', sa.String(64)),
            sa.Column('monitoring_message_id', sa.String(64)),
            sa.Column('status_reason', sa.String(64)),
            sa.Column('started_at', sa.DateTime),
            sa.Column('finished_at', sa.DateTime),
            sa.UniqueConstraint('run_uuid', 'target_index', name='uq_scheduled_run_target_index'),
        )
        op.create_index(
            'ix_scheduled_run_targets_workspace_run', 'scheduled_task_run_targets', ['workspace_uuid', 'run_uuid']
        )
    if 'scheduled_workspace_counters' not in existing:
        op.create_table(
            'scheduled_workspace_counters',
            sa.Column(
                'workspace_uuid', sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), primary_key=True
            ),
            sa.Column('running_count', sa.Integer, nullable=False, server_default='0'),
            sa.Column('updated_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
        )
    if 'scheduled_task_dispatch_index' not in existing:
        op.create_table(
            'scheduled_task_dispatch_index',
            sa.Column('task_uuid', sa.String(36), primary_key=True),
            sa.Column('workspace_uuid', sa.String(36), nullable=False),
            sa.Column('enabled', sa.Boolean, nullable=False),
            sa.Column('next_run_at', sa.DateTime),
            sa.Column('schedule_version', sa.Integer, nullable=False),
            sa.Column('updated_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
        )
        op.create_index('ix_sched_dispatch_due', 'scheduled_task_dispatch_index', ['enabled', 'next_run_at'])
        op.create_index(
            'ix_sched_dispatch_ws', 'scheduled_task_dispatch_index', ['workspace_uuid', 'enabled', 'next_run_at']
        )


def _set_rls(enabled: bool) -> None:
    conn = op.get_bind()
    if conn.dialect.name != 'postgresql':
        return
    existing = set(sa.inspect(conn).get_table_names())
    for table in TENANT_TABLES:
        if table not in existing:
            continue
        quoted = conn.dialect.identifier_preparer.quote(table)
        policy = conn.dialect.identifier_preparer.quote('langbot_workspace_isolation')
        if enabled:
            op.execute(sa.text(f'ALTER TABLE {quoted} ENABLE ROW LEVEL SECURITY'))
            op.execute(sa.text(f'ALTER TABLE {quoted} FORCE ROW LEVEL SECURITY'))
            op.execute(sa.text(f'DROP POLICY IF EXISTS {policy} ON {quoted}'))
            op.execute(
                sa.text(
                    f'CREATE POLICY {policy} ON {quoted} AS PERMISSIVE FOR ALL TO PUBLIC '
                    "USING (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), '')) "
                    "WITH CHECK (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))"
                )
            )
        else:
            op.execute(sa.text(f'DROP POLICY IF EXISTS {policy} ON {quoted}'))
            op.execute(sa.text(f'ALTER TABLE {quoted} NO FORCE ROW LEVEL SECURITY'))
            op.execute(sa.text(f'ALTER TABLE {quoted} DISABLE ROW LEVEL SECURITY'))


def upgrade() -> None:
    _create_tables()
    _set_rls(True)


def downgrade() -> None:
    _set_rls(False)
    inspector = sa.inspect(op.get_bind())
    existing = set(inspector.get_table_names())
    for table in (
        'scheduled_task_run_targets',
        'scheduled_task_runs',
        'scheduled_workspace_counters',
        'scheduled_tasks',
        'scheduled_task_dispatch_index',
    ):
        if table in existing:
            op.drop_table(table)
