"""Add global replica lease and idempotency tables for multi-Core deployments."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = '0080_replica_coordination'
down_revision = '0079_knowledge_retain_originals'
branch_labels = None
depends_on = None

LEASES_TABLE = 'replica_leases'
IDEMPOTENCY_TABLE = 'replica_idempotency_keys'
FENCING_COUNTER_TABLE = 'replica_fencing_counters'


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = set(inspector.get_table_names())

    if LEASES_TABLE not in existing:
        op.create_table(
            LEASES_TABLE,
            sa.Column('resource_kind', sa.String(64), primary_key=True),
            sa.Column('resource_key', sa.String(255), primary_key=True),
            sa.Column('owner_id', sa.String(64), nullable=False),
            sa.Column('fencing_token', sa.BigInteger(), nullable=False, server_default='1'),
            sa.Column('acquired_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column('expires_at', sa.DateTime(), nullable=False),
            sa.Column('metadata_json', sa.Text(), nullable=True),
        )
        op.create_index('ix_replica_leases_owner_kind', LEASES_TABLE, ['owner_id', 'resource_kind'])
        op.create_index('ix_replica_leases_kind_expires', LEASES_TABLE, ['resource_kind', 'expires_at'])

    if IDEMPOTENCY_TABLE not in existing:
        op.create_table(
            IDEMPOTENCY_TABLE,
            sa.Column('namespace', sa.String(128), primary_key=True),
            sa.Column('idempotency_key', sa.String(255), primary_key=True),
            sa.Column('owner_id', sa.String(64), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column('expires_at', sa.DateTime(), nullable=False),
        )
        op.create_index('ix_replica_idempotency_expires', IDEMPOTENCY_TABLE, ['expires_at'])

    if FENCING_COUNTER_TABLE not in existing:
        op.create_table(
            FENCING_COUNTER_TABLE,
            sa.Column('name', sa.String(64), primary_key=True),
            sa.Column('value', sa.BigInteger(), nullable=False, server_default='0'),
        )
        op.execute(sa.text(f"INSERT INTO {FENCING_COUNTER_TABLE} (name, value) VALUES ('lease_fencing_token', 0)"))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = set(inspector.get_table_names())

    if FENCING_COUNTER_TABLE in existing:
        op.drop_table(FENCING_COUNTER_TABLE)
    if IDEMPOTENCY_TABLE in existing:
        op.drop_table(IDEMPOTENCY_TABLE)
    if LEASES_TABLE in existing:
        op.drop_table(LEASES_TABLE)
