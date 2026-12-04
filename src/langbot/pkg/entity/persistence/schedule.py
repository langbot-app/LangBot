"""Persistent scheduling records.

The scheduler deliberately stores UTC-naive values because the persistence
layer uses timezone-less SQL ``DateTime`` columns on both supported engines.
"""

from __future__ import annotations

import datetime
import uuid as uuid_lib

import sqlalchemy as sa

from ...persistence.media import MediaReferenceJSON, MediaReferenceText
from .base import Base


def _uuid() -> str:
    return str(uuid_lib.uuid4())


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


class ScheduledTask(Base):
    __tablename__ = 'scheduled_tasks'

    uuid = sa.Column(sa.String(36), primary_key=True, default=_uuid)
    workspace_uuid = sa.Column(sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), nullable=False)
    owner_type = sa.Column(sa.String(16), nullable=False)
    owner_ref = sa.Column(sa.String(255), nullable=True)
    owner_plugin_id = sa.Column(sa.String(255), nullable=True)
    owner_key = sa.Column(sa.String(128), nullable=True)
    source_revision = sa.Column(sa.Integer, nullable=True)
    name = sa.Column(sa.String(255), nullable=False)
    description = sa.Column(sa.Text, nullable=False, default='')
    enabled = sa.Column(sa.Boolean, nullable=False, default=True, server_default=sa.true())
    manual_paused = sa.Column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    status = sa.Column(sa.String(24), nullable=False, default='active', server_default='active')
    archive_reason = sa.Column(sa.String(64), nullable=True)
    user_overridden_schedule = sa.Column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    schedule_type = sa.Column(sa.String(16), nullable=False)
    cron_expression = sa.Column(sa.String(128), nullable=True)
    interval_seconds = sa.Column(sa.Integer, nullable=True)
    run_at = sa.Column(sa.DateTime, nullable=True)
    timezone = sa.Column(sa.String(64), nullable=False, default='UTC', server_default='UTC')
    timezone_rule_version = sa.Column(sa.String(32), nullable=True)
    calendar_ref = sa.Column(sa.String(64), nullable=True)
    jitter_seconds = sa.Column(sa.Integer, nullable=False, default=0, server_default='0')
    remaining_runs = sa.Column(sa.Integer, nullable=True)
    misfire_policy = sa.Column(sa.String(16), nullable=False, default='skip', server_default='skip')
    concurrency_policy = sa.Column(sa.String(16), nullable=False, default='forbid', server_default='forbid')
    timeout_seconds = sa.Column(sa.Integer, nullable=False, default=300, server_default='300')
    retry_policy_json = sa.Column(
        sa.JSON, nullable=False, default=lambda: {'max_attempts': 0}, server_default='{"max_attempts": 0}'
    )
    circuit_state = sa.Column(sa.String(16), nullable=False, default='closed', server_default='closed')
    consecutive_failures = sa.Column(sa.Integer, nullable=False, default=0, server_default='0')
    circuit_open_until = sa.Column(sa.DateTime, nullable=True)
    action_type = sa.Column(sa.String(24), nullable=False)
    action_spec_json = sa.Column(MediaReferenceJSON, nullable=False)
    schedule_version = sa.Column(sa.Integer, nullable=False, default=1, server_default='1')
    next_run_at = sa.Column(sa.DateTime, nullable=True, index=True)
    last_run_at = sa.Column(sa.DateTime, nullable=True)
    last_run_status = sa.Column(sa.String(24), nullable=True)
    recent_runs_json = sa.Column(sa.JSON, nullable=False, default=list, server_default='[]')
    created_by = sa.Column(sa.String(255), nullable=True)
    created_at = sa.Column(sa.DateTime, nullable=False, default=_now, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime, nullable=False, default=_now, onupdate=_now, server_default=sa.func.now())
    archived_at = sa.Column(sa.DateTime, nullable=True)

    __table_args__ = (
        sa.UniqueConstraint(
            'workspace_uuid', 'owner_type', 'owner_ref', 'owner_key', name='uq_scheduled_task_owner_key'
        ),
        sa.Index('ix_scheduled_tasks_workspace_status_updated', 'workspace_uuid', 'status', 'updated_at'),
        sa.Index('ix_scheduled_tasks_workspace_owner', 'workspace_uuid', 'owner_type', 'owner_ref'),
    )


class ScheduledTaskRun(Base):
    __tablename__ = 'scheduled_task_runs'

    uuid = sa.Column(sa.String(36), primary_key=True, default=_uuid)
    workspace_uuid = sa.Column(sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), nullable=False)
    task_uuid = sa.Column(sa.String(36), sa.ForeignKey('scheduled_tasks.uuid', ondelete='CASCADE'), nullable=False)
    occurrence_key = sa.Column(sa.String(128), nullable=False)
    trigger_source = sa.Column(sa.String(16), nullable=False)
    scheduled_for = sa.Column(sa.DateTime, nullable=False)
    started_at = sa.Column(sa.DateTime, nullable=True)
    finished_at = sa.Column(sa.DateTime, nullable=True)
    status = sa.Column(sa.String(24), nullable=False)
    error_bucket = sa.Column(sa.String(32), nullable=True)
    status_reason = sa.Column(sa.String(64), nullable=True)
    attempt = sa.Column(sa.Integer, nullable=False, default=1, server_default='1')
    execution_owner_id = sa.Column(sa.String(36), nullable=True, index=True)
    execution_lease_expires_at = sa.Column(sa.DateTime, nullable=True, index=True)
    origin_schedule_task_uuid = sa.Column(sa.String(36), nullable=True)
    trigger_depth = sa.Column(sa.Integer, nullable=False, default=0, server_default='0')
    agent_run_id = sa.Column(sa.String(64), nullable=True)
    monitoring_message_id = sa.Column(sa.String(64), nullable=True)
    result_summary = sa.Column(MediaReferenceText, nullable=True)
    error_code = sa.Column(sa.String(64), nullable=True)
    error_message = sa.Column(sa.Text, nullable=True)
    created_at = sa.Column(sa.DateTime, nullable=False, default=_now, server_default=sa.func.now())

    __table_args__ = (
        sa.UniqueConstraint('task_uuid', 'occurrence_key', name='uq_scheduled_run_occurrence'),
        sa.Index('ix_scheduled_runs_workspace_task_created', 'workspace_uuid', 'task_uuid', 'created_at'),
        sa.Index('ix_scheduled_runs_workspace_status_lease', 'workspace_uuid', 'status', 'execution_lease_expires_at'),
    )


class ScheduledTaskRunTarget(Base):
    __tablename__ = 'scheduled_task_run_targets'

    uuid = sa.Column(sa.String(36), primary_key=True, default=_uuid)
    workspace_uuid = sa.Column(sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), nullable=False)
    run_uuid = sa.Column(sa.String(36), sa.ForeignKey('scheduled_task_runs.uuid', ondelete='CASCADE'), nullable=False)
    target_index = sa.Column(sa.Integer, nullable=False)
    target_type = sa.Column(sa.String(32), nullable=True)
    target_id = sa.Column(sa.String(255), nullable=True)
    status = sa.Column(sa.String(24), nullable=True)
    workflow_execution_id = sa.Column(sa.String(64), nullable=True)
    monitoring_message_id = sa.Column(sa.String(64), nullable=True)
    status_reason = sa.Column(sa.String(64), nullable=True)
    started_at = sa.Column(sa.DateTime, nullable=True)
    finished_at = sa.Column(sa.DateTime, nullable=True)

    __table_args__ = (
        sa.UniqueConstraint('run_uuid', 'target_index', name='uq_scheduled_run_target_index'),
        sa.Index('ix_scheduled_run_targets_workspace_run', 'workspace_uuid', 'run_uuid'),
    )


class ScheduledWorkspaceCounter(Base):
    __tablename__ = 'scheduled_workspace_counters'

    workspace_uuid = sa.Column(sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), primary_key=True)
    running_count = sa.Column(sa.Integer, nullable=False, default=0, server_default='0')
    updated_at = sa.Column(sa.DateTime, nullable=False, default=_now, onupdate=_now, server_default=sa.func.now())


class ScheduledTaskDispatchIndex(Base):
    __tablename__ = 'scheduled_task_dispatch_index'

    task_uuid = sa.Column(sa.String(36), primary_key=True)
    workspace_uuid = sa.Column(sa.String(36), nullable=False)
    enabled = sa.Column(sa.Boolean, nullable=False)
    next_run_at = sa.Column(sa.DateTime, nullable=True)
    schedule_version = sa.Column(sa.Integer, nullable=False)
    updated_at = sa.Column(sa.DateTime, nullable=False, default=_now, onupdate=_now, server_default=sa.func.now())

    __table_args__ = (
        sa.Index('ix_sched_dispatch_due', 'enabled', 'next_run_at'),
        sa.Index('ix_sched_dispatch_ws', 'workspace_uuid', 'enabled', 'next_run_at'),
    )
