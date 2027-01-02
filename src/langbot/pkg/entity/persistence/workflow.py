import sqlalchemy as sa

from ...persistence.media import MediaReferenceText
from .base import Base


class Workflow(Base):
    __tablename__ = 'workflows'
    delegation_approval = sa.Column(sa.JSON(none_as_null=True))
    config_revision = sa.Column(sa.String(32), nullable=False, server_default='0')

    uuid = sa.Column(sa.String(255), primary_key=True)
    workspace_uuid = sa.Column(
        sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), index=True, nullable=False
    )
    name = sa.Column(sa.String(255), nullable=False)
    description = sa.Column(sa.Text)
    emoji = sa.Column(sa.String(255))
    graph = sa.Column(sa.JSON, nullable=False)
    triggers = sa.Column(sa.JSON, nullable=False, server_default='[{"type":"message"}]')
    timezone = sa.Column(sa.String(100), nullable=False, server_default='UTC')
    created_at = sa.Column(sa.DateTime, nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime, nullable=False, server_default=sa.func.now(), onupdate=sa.func.now())


class WorkflowExecution(Base):
    __tablename__ = 'workflow_executions'
    __table_args__ = (sa.Index('ix_workflow_resume', 'workspace_uuid', 'status', 'lease_until'),)
    continuation = sa.Column(sa.JSON(none_as_null=True))
    lease_token = sa.Column(sa.String(32))
    lease_until = sa.Column(sa.DateTime)

    uuid = sa.Column(sa.String(255), primary_key=True)
    workspace_uuid = sa.Column(
        sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), index=True, nullable=False
    )
    workflow_uuid = sa.Column(sa.String(255), nullable=False, index=True)
    status = sa.Column(sa.String(255), nullable=False)
    trigger = sa.Column(sa.String(255), nullable=False)
    bot_uuid = sa.Column(sa.String(255))
    session_id = sa.Column(sa.String(255), nullable=False)
    input_text = sa.Column(MediaReferenceText(), nullable=False)
    handoff = sa.Column(sa.JSON)
    error = sa.Column(sa.Text)
    started_at = sa.Column(sa.DateTime, nullable=False)
    last_wait_at = sa.Column(sa.DateTime)
    finished_at = sa.Column(sa.DateTime)


class WorkflowExecutionStep(Base):
    __tablename__ = 'workflow_execution_steps'
    __table_args__ = (sa.UniqueConstraint('execution_uuid', 'seq'),)
    id = sa.Column(sa.Integer, primary_key=True)

    workspace_uuid = sa.Column(
        sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), index=True, nullable=False
    )
    execution_uuid = sa.Column(sa.String(255), nullable=False)
    seq = sa.Column(sa.Integer, nullable=False)
    node_id = sa.Column(sa.String(255), nullable=False)
    node_type = sa.Column(sa.String(255), nullable=False)
    node_name = sa.Column(sa.String(255), nullable=False)
    status = sa.Column(sa.String(255), nullable=False)
    branch = sa.Column(sa.String(255))
    inputs = sa.Column(MediaReferenceText(), nullable=False)
    outputs = sa.Column(MediaReferenceText(), nullable=False)
    error = sa.Column(sa.Text)
    started_at = sa.Column(sa.DateTime, nullable=False)
    finished_at = sa.Column(sa.DateTime)


class WorkflowMemory(Base):
    __tablename__ = 'workflow_memory'
    __table_args__ = (sa.UniqueConstraint('workspace_uuid', 'workflow_uuid', 'scope', 'scope_id', 'key'),)
    id = sa.Column(sa.Integer, primary_key=True)

    workspace_uuid = sa.Column(
        sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), index=True, nullable=False
    )
    workflow_uuid = sa.Column(sa.String(255), nullable=False)
    scope = sa.Column(sa.String(16), nullable=False)
    scope_id = sa.Column(sa.String(255), nullable=False)
    key = sa.Column(sa.String(255), nullable=False)
    value = sa.Column(MediaReferenceText(), nullable=False)
    updated_at = sa.Column(sa.DateTime, nullable=False, server_default=sa.func.now(), onupdate=sa.func.now())
    expires_at = sa.Column(sa.DateTime)


class WorkflowVersion(Base):
    """A saved state of a workflow; restoring one saves it again as the newest."""

    __tablename__ = 'workflow_versions'
    __table_args__ = (sa.UniqueConstraint('workflow_uuid', 'version'),)

    uuid = sa.Column(sa.String(36), primary_key=True)
    workspace_uuid = sa.Column(
        sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), index=True, nullable=False
    )
    workflow_uuid = sa.Column(
        sa.String(255), sa.ForeignKey('workflows.uuid', ondelete='CASCADE'), index=True, nullable=False
    )
    version = sa.Column(sa.Integer, nullable=False)
    name = sa.Column(sa.String(255), nullable=False)
    graph = sa.Column(sa.JSON, nullable=False)
    timezone = sa.Column(sa.String(100), nullable=False, server_default='UTC')
    #: Kind of principal that saved it (account, api_key, plugin, ...).
    saved_by = sa.Column(sa.String(255))
    note = sa.Column(sa.String(255))
    created_at = sa.Column(sa.DateTime, nullable=False, server_default=sa.func.now())


class WorkflowTable(Base):
    """A small table of the Workspace that workflows read and write rows of."""

    __tablename__ = 'workflow_tables'

    uuid = sa.Column(sa.String(36), primary_key=True)
    workspace_uuid = sa.Column(
        sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), index=True, nullable=False
    )
    name = sa.Column(sa.String(255), nullable=False)
    description = sa.Column(sa.Text)
    #: [{key, label, type: text | number | boolean | date}]
    columns = sa.Column(sa.JSON, nullable=False)
    created_at = sa.Column(sa.DateTime, nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime, nullable=False, server_default=sa.func.now(), onupdate=sa.func.now())


class WorkflowTableRow(Base):
    __tablename__ = 'workflow_table_rows'

    uuid = sa.Column(sa.String(36), primary_key=True)
    workspace_uuid = sa.Column(
        sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), index=True, nullable=False
    )
    table_uuid = sa.Column(
        sa.String(36), sa.ForeignKey('workflow_tables.uuid', ondelete='CASCADE'), index=True, nullable=False
    )
    data = sa.Column(MediaReferenceText(), nullable=False)
    created_at = sa.Column(sa.DateTime, nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime, nullable=False, server_default=sa.func.now(), onupdate=sa.func.now())
