"""Associate an optional machine slot with a Workspace credential."""

from alembic import op
import sqlalchemy as sa

revision = '0082_runtime_pairing'
down_revision = '0081_editor_revisions'
branch_labels = None
depends_on = None


def _discovery_expiry(*, utc: bool):
    # The ORM stores UTC without a time zone. Comparing to a timestamptz
    # would reinterpret the stored deadline in each connection's time zone.
    now = "timezone('UTC', CURRENT_TIMESTAMP)" if utc else 'CURRENT_TIMESTAMP'
    # Stamped historical schemas can contain the table without the original policy.
    op.execute('DROP POLICY IF EXISTS langbot_api_key_discovery ON api_keys')
    op.execute(f"""CREATE POLICY langbot_api_key_discovery ON api_keys FOR SELECT USING (
        key_hash::text = NULLIF(current_setting('langbot.api_key_hash', true), '')
        AND status = 'active' AND (expires_at IS NULL OR expires_at > {now})
    )""")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table('api_keys'):
        return
    if 'runtime_id' not in {c['name'] for c in inspector.get_columns('api_keys')}:
        op.add_column('api_keys', sa.Column('runtime_id', sa.String(63), nullable=True))
    if 'uq_api_keys_runtime' not in {i['name'] for i in inspector.get_indexes('api_keys')}:
        op.create_index('uq_api_keys_runtime', 'api_keys', ['workspace_uuid', 'runtime_id'], unique=True)

    if not inspector.has_table('execution_runtimes'):
        op.create_table(
            'execution_runtimes',
            sa.Column(
                'workspace_uuid', sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), primary_key=True
            ),
            sa.Column('runtime_id', sa.String(63), primary_key=True),
            sa.Column('name', sa.String(64), nullable=False),
            sa.Column('paired', sa.Boolean(), nullable=False),
            sa.Column('shared', sa.Boolean(), nullable=False),
            sa.Column('owner_uuid', sa.String(36), sa.ForeignKey('users.uuid', ondelete='SET NULL')),
            sa.Column('inventory', sa.JSON(), nullable=False),
            sa.Column('last_seen', sa.DateTime()),
        )
    if op.get_bind().dialect.name == 'postgresql':
        _discovery_expiry(utc=True)
        op.execute('ALTER TABLE execution_runtimes ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE execution_runtimes FORCE ROW LEVEL SECURITY')
        op.execute('DROP POLICY IF EXISTS langbot_workspace_isolation ON execution_runtimes')
        op.execute("""CREATE POLICY langbot_workspace_isolation ON execution_runtimes
            USING (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))
            WITH CHECK (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))""")


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if inspector.has_table('execution_runtimes'):
        if conn.dialect.name == 'postgresql':
            op.execute('SET LOCAL row_security = off')
        # A revoked key cannot become usable when the runtime_id column goes away.
        # Keep the guard for live, pending and incomplete pairings.
        unsafe = sa.text("""
            SELECT 1 FROM execution_runtimes r WHERE r.paired AND NOT EXISTS (
                SELECT 1 FROM api_keys k WHERE k.workspace_uuid = r.workspace_uuid
                AND k.runtime_id = r.runtime_id AND k.status = 'revoked'
            ) LIMIT 1
        """)
        if conn.execute(unsafe).first():
            raise RuntimeError('Revoke paired runtime credentials before downgrade')
        op.drop_table('execution_runtimes')
    if inspector.has_table('api_keys') and 'runtime_id' in {c['name'] for c in inspector.get_columns('api_keys')}:
        if conn.dialect.name == 'postgresql':
            _discovery_expiry(utc=False)
        op.drop_index('uq_api_keys_runtime', table_name='api_keys')
        op.drop_column('api_keys', 'runtime_id')
