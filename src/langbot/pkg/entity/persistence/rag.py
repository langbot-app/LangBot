import sqlalchemy
from .base import Base


class KnowledgeBase(Base):
    __tablename__ = 'knowledge_bases'
    config_revision = sqlalchemy.Column(sqlalchemy.String(32), nullable=False, server_default='0')
    uuid = sqlalchemy.Column(sqlalchemy.String(255), primary_key=True, unique=True)
    workspace_uuid = sqlalchemy.Column(
        sqlalchemy.String(36),
        sqlalchemy.ForeignKey('workspaces.uuid', ondelete='CASCADE'),
        nullable=False,
    )
    deleting = sqlalchemy.Column(sqlalchemy.Boolean, nullable=False, default=False, server_default=sqlalchemy.false())
    name = sqlalchemy.Column(sqlalchemy.String, index=True)
    description = sqlalchemy.Column(sqlalchemy.Text)
    emoji = sqlalchemy.Column(sqlalchemy.String(10), nullable=True, default='📚')
    created_at = sqlalchemy.Column(sqlalchemy.DateTime, default=sqlalchemy.func.now())
    updated_at = sqlalchemy.Column(sqlalchemy.DateTime, default=sqlalchemy.func.now(), onupdate=sqlalchemy.func.now())
    # New fields for plugin-based RAG
    knowledge_engine_plugin_id = sqlalchemy.Column(sqlalchemy.String, nullable=True)
    collection_id = sqlalchemy.Column(sqlalchemy.String, nullable=True)
    # Server-managed compatibility marker.  Pre-tenancy installations stored
    # vectors directly under ``collection_id``; new knowledge bases use a
    # tenant-derived opaque physical collection instead.
    legacy_vector_collection = sqlalchemy.Column(
        sqlalchemy.Boolean,
        nullable=False,
        default=False,
        server_default=sqlalchemy.false(),
    )
    creation_settings = sqlalchemy.Column(sqlalchemy.JSON, nullable=True, default=None)
    retain_originals = sqlalchemy.Column(
        sqlalchemy.Boolean, nullable=False, default=False, server_default=sqlalchemy.false()
    )
    # Keep pre-existing plugin-owned collections on their original storage path.
    retrieval_mode = sqlalchemy.Column(sqlalchemy.String(16), nullable=False, default='legacy', server_default='legacy')
    retrieval_settings = sqlalchemy.Column(sqlalchemy.JSON, nullable=True, default=None)
    initialized = sqlalchemy.Column(
        sqlalchemy.Boolean,
        nullable=False,
        default=True,
        server_default=sqlalchemy.true(),
    )
    # Server-selected pgvector dimension. ``None`` means no embedding has been
    # written yet; the first pgvector upsert binds it atomically.
    embedding_dimension = sqlalchemy.Column(sqlalchemy.Integer, nullable=True)

    # An operation token fences workers across processes. Keep progress durable for reconnecting clients.
    vector_operation = sqlalchemy.Column(sqlalchemy.String(36), nullable=True)
    vector_index_state = sqlalchemy.Column(sqlalchemy.JSON, nullable=True)

    # Field sets for different operations
    MUTABLE_FIELDS = {'name', 'description', 'emoji', 'retrieval_settings', 'retain_originals'}
    """Fields that can be updated after creation."""

    CREATE_FIELDS = MUTABLE_FIELDS | {'uuid', 'knowledge_engine_plugin_id', 'collection_id', 'creation_settings'}
    """Fields used when creating a new knowledge base."""

    ALL_DB_FIELDS = CREATE_FIELDS | {
        'workspace_uuid',
        'config_revision',
        'deleting',
        'legacy_vector_collection',
        'retrieval_mode',
        'embedding_dimension',
        'initialized',
        'vector_operation',
        'vector_index_state',
        'created_at',
        'updated_at',
    }
    """All fields stored in database (for loading from DB row)."""

    __table_args__ = (
        sqlalchemy.UniqueConstraint('workspace_uuid', 'uuid', name='uq_knowledge_bases_workspace_uuid'),
        sqlalchemy.Index('ix_knowledge_bases_workspace_name', 'workspace_uuid', 'name'),
        sqlalchemy.Index(
            'uq_knowledge_bases_workspace_collection',
            'workspace_uuid',
            'collection_id',
            unique=True,
            sqlite_where=sqlalchemy.text('collection_id IS NOT NULL'),
            postgresql_where=sqlalchemy.text('collection_id IS NOT NULL'),
        ),
        sqlalchemy.CheckConstraint(
            'embedding_dimension IS NULL OR embedding_dimension > 0',
            name='ck_knowledge_bases_embedding_dimension_positive',
        ),
    )


class File(Base):
    __tablename__ = 'knowledge_base_files'
    uuid = sqlalchemy.Column(sqlalchemy.String(255), primary_key=True, unique=True)
    workspace_uuid = sqlalchemy.Column(
        sqlalchemy.String(36),
        sqlalchemy.ForeignKey('workspaces.uuid', ondelete='CASCADE'),
        nullable=False,
    )
    kb_id = sqlalchemy.Column(sqlalchemy.String(255), nullable=True)
    file_name = sqlalchemy.Column(sqlalchemy.String)
    # Some historical file_name values are storage keys and must remain immutable.
    display_name = sqlalchemy.Column(sqlalchemy.String(255), nullable=True)
    extension = sqlalchemy.Column(sqlalchemy.String)
    created_at = sqlalchemy.Column(sqlalchemy.DateTime, default=sqlalchemy.func.now())
    status = sqlalchemy.Column(
        sqlalchemy.String, default='pending'
    )  # pending, processing, completed, failed, interrupted
    # Server-owned engine identity; the public Host file UUID never changes.
    engine_document_id = sqlalchemy.Column(sqlalchemy.Text, nullable=True)
    artifact_id = sqlalchemy.Column(sqlalchemy.String(40), nullable=True)
    index_generation = sqlalchemy.Column(sqlalchemy.String(128), nullable=True)
    document_version = sqlalchemy.Column(sqlalchemy.Integer, nullable=False, default=0, server_default='0')

    __table_args__ = (
        sqlalchemy.UniqueConstraint('workspace_uuid', 'uuid', name='uq_knowledge_base_files_workspace_uuid'),
        sqlalchemy.ForeignKeyConstraint(
            ['workspace_uuid', 'kb_id'],
            ['knowledge_bases.workspace_uuid', 'knowledge_bases.uuid'],
            name='fk_knowledge_base_files_workspace_kb',
            ondelete='CASCADE',
        ),
        sqlalchemy.ForeignKeyConstraint(
            ['workspace_uuid', 'artifact_id'],
            ['artifacts.workspace_uuid', 'artifacts.id'],
            name='fk_knowledge_file_artifact',
            ondelete='RESTRICT',
        ),
        sqlalchemy.Index('ix_knowledge_base_files_workspace_kb', 'workspace_uuid', 'kb_id'),
    )


class KnowledgeFileVersion(Base):
    """Immutable Markdown revisions. The owning file supplies the knowledge-base identity."""

    __tablename__ = 'knowledge_file_versions'
    workspace_uuid = sqlalchemy.Column(sqlalchemy.String(36), primary_key=True)
    file_id = sqlalchemy.Column(sqlalchemy.String(255), primary_key=True)
    version = sqlalchemy.Column(sqlalchemy.Integer, primary_key=True)
    markdown = sqlalchemy.Column(sqlalchemy.Text, nullable=False)
    created_at = sqlalchemy.Column(sqlalchemy.DateTime, nullable=False, server_default=sqlalchemy.func.now())

    __table_args__ = (
        sqlalchemy.ForeignKeyConstraint(
            ['workspace_uuid', 'file_id'],
            ['knowledge_base_files.workspace_uuid', 'knowledge_base_files.uuid'],
            ondelete='CASCADE',
        ),
    )


class Chunk(Base):
    __tablename__ = 'knowledge_base_chunks'
    uuid = sqlalchemy.Column(sqlalchemy.String(255), primary_key=True, unique=True)
    workspace_uuid = sqlalchemy.Column(
        sqlalchemy.String(36),
        sqlalchemy.ForeignKey('workspaces.uuid', ondelete='CASCADE'),
        nullable=False,
    )
    file_id = sqlalchemy.Column(sqlalchemy.String(255), nullable=True)
    text = sqlalchemy.Column(sqlalchemy.Text)

    __table_args__ = (
        sqlalchemy.ForeignKeyConstraint(
            ['workspace_uuid', 'file_id'],
            ['knowledge_base_files.workspace_uuid', 'knowledge_base_files.uuid'],
            name='fk_knowledge_base_chunks_workspace_file',
            ondelete='CASCADE',
        ),
        sqlalchemy.Index('ix_knowledge_base_chunks_workspace_file', 'workspace_uuid', 'file_id'),
    )


class KnowledgeDocument(Base):
    """Engine document IDs are local to a collection, unlike Host file UUIDs."""

    __tablename__ = 'knowledge_documents'
    workspace_uuid = sqlalchemy.Column(sqlalchemy.String(36), primary_key=True)
    kb_id = sqlalchemy.Column(sqlalchemy.String(255), primary_key=True)
    document_id = sqlalchemy.Column(sqlalchemy.String(255), primary_key=True)
    name = sqlalchemy.Column(sqlalchemy.Text)

    __table_args__ = (
        sqlalchemy.ForeignKeyConstraint(
            ['workspace_uuid', 'kb_id'],
            ['knowledge_bases.workspace_uuid', 'knowledge_bases.uuid'],
            ondelete='CASCADE',
        ),
    )


class KnowledgeTextChunk(Base):
    __tablename__ = 'knowledge_text_chunks'
    # Stable integer key for the SQLite FTS5 external content index.
    id = sqlalchemy.Column(sqlalchemy.Integer, primary_key=True)
    workspace_uuid = sqlalchemy.Column(sqlalchemy.String(36), nullable=False)
    kb_id = sqlalchemy.Column(sqlalchemy.String(255), nullable=False)
    document_id = sqlalchemy.Column(sqlalchemy.String(255), nullable=False)
    chunk_id = sqlalchemy.Column(sqlalchemy.String(255), nullable=False)
    position = sqlalchemy.Column(sqlalchemy.Integer, nullable=False)
    text = sqlalchemy.Column(sqlalchemy.Text, nullable=False)
    attributes = sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    indexed_text = sqlalchemy.Column(sqlalchemy.Text, nullable=False)

    __table_args__ = (
        sqlalchemy.ForeignKeyConstraint(
            ['workspace_uuid', 'kb_id', 'document_id'],
            ['knowledge_documents.workspace_uuid', 'knowledge_documents.kb_id', 'knowledge_documents.document_id'],
            ondelete='CASCADE',
        ),
        sqlalchemy.UniqueConstraint('workspace_uuid', 'kb_id', 'chunk_id'),
        sqlalchemy.Index('ix_knowledge_text_document', 'workspace_uuid', 'kb_id', 'document_id', 'position'),
    )
