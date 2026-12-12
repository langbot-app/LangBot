"""Join the plugin activity and knowledge indexing migration branches."""

revision = '0073_merge_plugin_knowledge'
down_revision = ('0070_backfill_plugin_inbound', '0072_knowledge_vector_index')
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
