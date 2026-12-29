"""PostgreSQL-backed coordination entities for multi-replica Core deployments.

These global tables coordinate multiple Core processes sharing the same
PostgreSQL database and Workspace (same ``system.instance_id``). They follow
the same UTC-naive ``DateTime`` convention as the rest of the persistence layer.
"""

from __future__ import annotations

import sqlalchemy

from .base import Base


class ReplicaLease(Base):
    """Fenced lease row coordinating exclusive ownership across Core replicas."""

    __tablename__ = 'replica_leases'

    resource_kind = sqlalchemy.Column(sqlalchemy.String(64), primary_key=True)
    resource_key = sqlalchemy.Column(sqlalchemy.String(255), primary_key=True)
    owner_id = sqlalchemy.Column(sqlalchemy.String(64), nullable=False)
    fencing_token = sqlalchemy.Column(sqlalchemy.BigInteger, nullable=False, server_default='1')
    acquired_at = sqlalchemy.Column(sqlalchemy.DateTime, nullable=False, server_default=sqlalchemy.func.now())
    expires_at = sqlalchemy.Column(sqlalchemy.DateTime, nullable=False)
    metadata_json = sqlalchemy.Column(sqlalchemy.Text, nullable=True)

    __table_args__ = (
        sqlalchemy.Index('ix_replica_leases_owner_kind', 'owner_id', 'resource_kind'),
        sqlalchemy.Index('ix_replica_leases_kind_expires', 'resource_kind', 'expires_at'),
    )


class ReplicaIdempotencyKey(Base):
    """Cross-replica idempotency reservation for HTTP/webhook ingress."""

    __tablename__ = 'replica_idempotency_keys'

    namespace = sqlalchemy.Column(sqlalchemy.String(128), primary_key=True)
    idempotency_key = sqlalchemy.Column(sqlalchemy.String(255), primary_key=True)
    owner_id = sqlalchemy.Column(sqlalchemy.String(64), nullable=False)
    created_at = sqlalchemy.Column(sqlalchemy.DateTime, nullable=False, server_default=sqlalchemy.func.now())
    expires_at = sqlalchemy.Column(sqlalchemy.DateTime, nullable=False)

    __table_args__ = (sqlalchemy.Index('ix_replica_idempotency_expires', 'expires_at'),)


class ReplicaFencingCounter(Base):
    """Durable global generation source for monotonically increasing lease fencing tokens.

    Keeping this counter outside the lease rows ensures reacquisition after
    release, expiry, or expired-row pruning never reuses an older generation.
    """

    __tablename__ = 'replica_fencing_counters'

    name = sqlalchemy.Column(sqlalchemy.String(64), primary_key=True)
    value = sqlalchemy.Column(sqlalchemy.BigInteger, nullable=False, server_default='0')
