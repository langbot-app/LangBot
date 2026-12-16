"""Store new knowledge documents and searchable chunks in the business database."""

import sqlalchemy as sa
from alembic import op

revision = '0075_knowledge_full_text'
down_revision = '0074_drop_workflow_is_enabled'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table('knowledge_bases'):
        return
    if 'retrieval_mode' not in {c['name'] for c in inspector.get_columns('knowledge_bases')}:
        op.add_column(
            'knowledge_bases', sa.Column('retrieval_mode', sa.String(16), nullable=False, server_default='legacy')
        )

    if not inspector.has_table('knowledge_documents'):
        op.create_table(
            'knowledge_documents',
            sa.Column('workspace_uuid', sa.String(36), primary_key=True),
            sa.Column('kb_id', sa.String(255), primary_key=True),
            sa.Column('document_id', sa.String(255), primary_key=True),
            sa.Column('name', sa.Text),
            sa.ForeignKeyConstraint(
                ['workspace_uuid', 'kb_id'],
                ['knowledge_bases.workspace_uuid', 'knowledge_bases.uuid'],
                ondelete='CASCADE',
            ),
        )
    if not inspector.has_table('knowledge_text_chunks'):
        op.create_table(
            'knowledge_text_chunks',
            sa.Column('id', sa.Integer, primary_key=True),
            sa.Column('workspace_uuid', sa.String(36), nullable=False),
            sa.Column('kb_id', sa.String(255), nullable=False),
            sa.Column('document_id', sa.String(255), nullable=False),
            sa.Column('chunk_id', sa.String(255), nullable=False),
            sa.Column('position', sa.Integer, nullable=False),
            sa.Column('text', sa.Text, nullable=False),
            sa.Column('attributes', sa.JSON, nullable=False),
            sa.Column('indexed_text', sa.Text, nullable=False),
            sa.ForeignKeyConstraint(
                ['workspace_uuid', 'kb_id', 'document_id'],
                ['knowledge_documents.workspace_uuid', 'knowledge_documents.kb_id', 'knowledge_documents.document_id'],
                ondelete='CASCADE',
            ),
            sa.UniqueConstraint('workspace_uuid', 'kb_id', 'chunk_id'),
        )
        op.create_index(
            'ix_knowledge_text_document',
            'knowledge_text_chunks',
            ['workspace_uuid', 'kb_id', 'document_id', 'position'],
        )

    if conn.dialect.name == 'postgresql':
        for table in ('knowledge_documents', 'knowledge_text_chunks'):
            op.execute(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')
            op.execute(f'ALTER TABLE {table} FORCE ROW LEVEL SECURITY')
            op.execute(f'DROP POLICY IF EXISTS langbot_workspace_isolation ON {table}')
            op.execute(f"""CREATE POLICY langbot_workspace_isolation ON {table}
                USING (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))
                WITH CHECK (workspace_uuid::text = NULLIF(current_setting('langbot.workspace_uuid', true), ''))""")
        op.execute("""ALTER TABLE knowledge_text_chunks ADD COLUMN IF NOT EXISTS search_vector tsvector
            GENERATED ALWAYS AS (to_tsvector('simple', indexed_text)) STORED""")
        op.execute(
            'CREATE INDEX IF NOT EXISTS ix_knowledge_text_search ON knowledge_text_chunks USING GIN (search_vector)'
        )
    else:
        install_sqlite_fts(conn)


def install_sqlite_fts(conn: sa.Connection) -> bool:
    """Keep vector-only installations usable on SQLite builds without FTS5."""
    try:
        conn.exec_driver_sql("""CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_text_fts USING fts5(
            indexed_text, content='knowledge_text_chunks', content_rowid='id',
            tokenize='porter unicode61 remove_diacritics 2')""")
    except sa.exc.OperationalError as exc:
        if 'no such module: fts5' in str(exc.orig).lower():
            return False
        raise
    insert = 'INSERT INTO knowledge_text_fts(rowid, indexed_text) VALUES (new.id, new.indexed_text);'
    delete = """INSERT INTO knowledge_text_fts(knowledge_text_fts, rowid, indexed_text)
        VALUES ('delete', old.id, old.indexed_text);"""
    for event, body in [('insert', insert), ('delete', delete), ('update', delete + insert)]:
        conn.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS knowledge_text_fts_{event}
            AFTER {event} ON knowledge_text_chunks BEGIN {body} END""")
    conn.exec_driver_sql("INSERT INTO knowledge_text_fts(knowledge_text_fts) VALUES ('rebuild')")
    return True


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table('knowledge_bases'):
        return
    if conn.dialect.name == 'postgresql':
        # Inspect all Workspaces or fail closed when the migrator cannot see them.
        op.execute('SET LOCAL row_security = off')
    if conn.execute(sa.text("SELECT 1 FROM knowledge_bases WHERE retrieval_mode = 'full_text' LIMIT 1")).first():
        raise RuntimeError('Cannot downgrade while full-text knowledge bases exist')
    if conn.dialect.name == 'sqlite':
        op.execute('DROP TABLE IF EXISTS knowledge_text_fts')
    op.drop_table('knowledge_text_chunks')
    op.drop_table('knowledge_documents')
    op.drop_column('knowledge_bases', 'retrieval_mode')
