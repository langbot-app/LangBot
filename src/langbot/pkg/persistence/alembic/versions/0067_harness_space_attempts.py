"""Persist Harness Space browser authorization attempts."""

from alembic import op

from langbot.pkg.entity.persistence.harness_space import HarnessSpaceAttempt

revision = '0067_harness_space_attempts'
down_revision = '0066_harness_handoff'
branch_labels = None
depends_on = None


def upgrade():
    HarnessSpaceAttempt.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    HarnessSpaceAttempt.__table__.drop(op.get_bind(), checkfirst=True)
