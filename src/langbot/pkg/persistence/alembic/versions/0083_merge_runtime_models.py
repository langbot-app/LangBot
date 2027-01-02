"""Join runtime pairing and model flag removal without replaying either migration."""

revision = '0083_merge_runtime_models'
down_revision = ('0082_drop_model_abilities', '0082_runtime_pairing')
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
