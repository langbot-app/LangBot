"""Durable browser authorization attempts for Harness devices."""

import sqlalchemy as sa

from .base import Base


class HarnessSpaceAttempt(Base):
    __tablename__ = 'harness_space_attempts'

    id = sa.Column(sa.String(36), primary_key=True)
    instance_uuid = sa.Column(sa.String(36), nullable=False)
    origin = sa.Column(sa.Text, nullable=False)
    expires_at = sa.Column(sa.BigInteger, nullable=False, index=True)
    launch_hash = sa.Column(sa.String(64), unique=True)
    poll_hash = sa.Column(sa.String(64), nullable=False)
    state_hash = sa.Column(sa.String(64), unique=True)
    cookie_hash = sa.Column(sa.String(64))
    phase = sa.Column(sa.String(16), nullable=False)
    device = sa.Column(sa.JSON, nullable=False)
    result = sa.Column(sa.JSON)
