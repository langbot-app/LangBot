"""Join the operation log and knowledge retention migration branches."""

revision = '0075_merge_audit_knowledge'
down_revision = ('0071_operation_log_unknown', '0074_knowledge_retain_originals')
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
