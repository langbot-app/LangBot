"""Converge existing Workflow databases with the runtime and model migrations."""

revision = '0084_merge_workflow_runtime'
down_revision = ('0083_merge_runtime_models', '0083_workflow_delegation')
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
