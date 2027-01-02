"""Stable identity and last advertised capabilities. Presence belongs to the live gateway."""

import sqlalchemy as sa

from .base import Base


class ExecutionRuntime(Base):
    __tablename__ = 'execution_runtimes'

    workspace_uuid = sa.Column(sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), primary_key=True)
    runtime_id = sa.Column(sa.String(63), primary_key=True)
    name = sa.Column(sa.String(64), nullable=False)
    paired = sa.Column(sa.Boolean, nullable=False)
    shared = sa.Column(sa.Boolean, nullable=False)
    # A deleted account must not turn a personal runtime into a shared resource.
    owner_uuid = sa.Column(sa.String(36), sa.ForeignKey('users.uuid', ondelete='SET NULL'), nullable=True)
    inventory = sa.Column(sa.JSON, nullable=False, default=dict)
    last_seen = sa.Column(sa.DateTime, nullable=True)
