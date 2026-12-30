"""Merge assistant approval modes with operation-log migration history."""

revision = '0072_merge_assistant_approval'
down_revision = ('0069_assistant_checkpoint_reason', '0071_operation_log_unknown')
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
