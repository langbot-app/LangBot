from __future__ import annotations

import posixpath
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

import sqlalchemy

from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.persistence import rag as persistence_rag
from langbot.pkg.workspace.errors import WorkspaceNotFoundError

from .text_store import TextStore

if TYPE_CHECKING:
    from langbot.pkg.core import app


_WINDOWS_ABSOLUTE_PATH_PATTERN = re.compile(r'^[A-Za-z]:/')


class RAGRuntimeService:
    """Service to handle RAG-related requests from plugins (Runtime).

    This service acts as the bridge between plugin RPC requests and
    LangBot's infrastructure (embedding models, vector databases, file storage).
    """

    def __init__(self, ap: app.Application):
        self.ap = ap
        self.text_store = TextStore(ap)

    async def _validate_execution_context(self, execution_context: ExecutionContext) -> None:
        if not isinstance(execution_context, ExecutionContext):
            raise WorkspaceRequiredError('ExecutionContext is required for RAG runtime access')
        if (
            not execution_context.instance_uuid.strip()
            or not execution_context.workspace_uuid.strip()
            or execution_context.placement_generation <= 0
        ):
            raise WorkspaceRequiredError('A complete active ExecutionContext is required')
        workspace_service = getattr(self.ap, 'workspace_service', None)
        if workspace_service is None:
            raise WorkspaceRequiredError('Workspace execution service is unavailable')
        binding = await workspace_service.get_execution_binding(
            execution_context.workspace_uuid,
            expected_generation=execution_context.placement_generation,
        )
        if binding.instance_uuid != execution_context.instance_uuid:
            raise WorkspaceRequiredError('ExecutionContext belongs to another LangBot instance')

    async def _resolve_knowledge_base(
        self,
        execution_context: ExecutionContext,
        collection_id: str,
        *,
        for_write: bool = False,
    ) -> tuple[str, str]:
        """Resolve a plugin logical handle to a Workspace-owned KB UUID and storage mode.

        ``for_write`` refuses knowledge bases whose deletion has started, so an
        ingestion that outlived its Core cannot repopulate a dropped collection.
        """

        await self._validate_execution_context(execution_context)
        if not isinstance(collection_id, str) or not collection_id.strip():
            raise WorkspaceNotFoundError('Knowledge base not found')
        statement = (
            sqlalchemy.select(persistence_rag.KnowledgeBase.uuid, persistence_rag.KnowledgeBase.retrieval_mode)
            .where(persistence_rag.KnowledgeBase.workspace_uuid == execution_context.workspace_uuid)
            .where(
                sqlalchemy.or_(
                    persistence_rag.KnowledgeBase.uuid == collection_id,
                    persistence_rag.KnowledgeBase.collection_id == collection_id,
                )
            )
            .limit(1)
        )
        if for_write:
            statement = statement.where(persistence_rag.KnowledgeBase.deleting.is_(False))
        result = await self.ap.persistence_mgr.execute_async(statement)
        row = result.first()
        if row is None:
            raise WorkspaceNotFoundError('Knowledge base not found')
        return row[0], row[1]

    async def vector_upsert(
        self,
        execution_context: ExecutionContext,
        collection_id: str,
        vectors: list[list[float]] | None,
        ids: list[str],
        metadata: list[dict[str, Any]] | None = None,
        documents: list[str] | None = None,
    ) -> None:
        """Handle VECTOR_UPSERT action."""
        knowledge_base_uuid, mode = await self._resolve_knowledge_base(execution_context, collection_id, for_write=True)
        if mode == 'full_text':
            if vectors is not None:
                raise ValueError('A text-only knowledge base cannot store embeddings')
            if documents is None or metadata is None:
                raise ValueError('Text indexing requires documents and file metadata')
            await self.text_store.upsert(execution_context, knowledge_base_uuid, ids, documents, metadata)
            return
        if vectors is None:
            raise ValueError('This knowledge base requires embeddings')
        if len(vectors) != len(ids):
            raise ValueError('vectors and ids must have the same length')
        if metadata is not None and len(metadata) != len(vectors):
            raise ValueError('metadata must have the same length as vectors')
        if documents is not None and len(documents) != len(vectors):
            raise ValueError('documents must have the same length as vectors')
        metadatas = metadata if metadata else [{} for _ in vectors]
        await self.ap.vector_db_mgr.upsert(
            execution_context=execution_context,
            knowledge_base_uuid=knowledge_base_uuid,
            vectors=vectors,
            ids=ids,
            metadata=metadatas,
            documents=documents,
        )

    async def vector_search(
        self,
        execution_context: ExecutionContext,
        collection_id: str,
        query_vector: list[float],
        top_k: int,
        filters: dict[str, Any] | None = None,
        search_type: str = 'vector',
        query_text: str = '',
        vector_weight: float | None = None,
    ) -> list[dict[str, Any]]:
        """Handle VECTOR_SEARCH action."""
        knowledge_base_uuid, mode = await self._resolve_knowledge_base(execution_context, collection_id)
        if mode == 'full_text':
            return await self.text_store.search(execution_context, knowledge_base_uuid, query_text, top_k, filters)
        return await self.ap.vector_db_mgr.search(
            execution_context=execution_context,
            knowledge_base_uuid=knowledge_base_uuid,
            query_vector=query_vector,
            limit=top_k,
            filter=filters,
            search_type=search_type,
            query_text=query_text,
            vector_weight=vector_weight,
        )

    async def vector_delete(
        self,
        execution_context: ExecutionContext,
        collection_id: str,
        file_ids: list[str] | None = None,
        filters: dict[str, Any] | None = None,
    ) -> int:
        """Handle VECTOR_DELETE action.

        Deletes vectors associated with the given file IDs from the collection.
        Each file_id corresponds to a document whose vectors will be removed.

        Args:
            collection_id: The collection to delete from.
            file_ids: File IDs whose associated vectors should be deleted.
                Each file_id maps to a set of vectors stored with that file_id
                in their metadata.
            filters: Optional metadata predicates when file IDs are absent.
        """
        knowledge_base_uuid, mode = await self._resolve_knowledge_base(execution_context, collection_id)
        if mode == 'full_text':
            return await self.text_store.delete(execution_context, knowledge_base_uuid, file_ids, filters)
        count = 0
        if file_ids:
            await self.ap.vector_db_mgr.delete_by_file_id(
                execution_context=execution_context,
                knowledge_base_uuid=knowledge_base_uuid,
                file_ids=file_ids,
            )
            count = len(file_ids)
        elif filters:
            count = await self.ap.vector_db_mgr.delete_by_filter(
                execution_context=execution_context,
                knowledge_base_uuid=knowledge_base_uuid,
                filter=filters,
            )
        return count

    async def vector_list(
        self,
        execution_context: ExecutionContext,
        collection_id: str,
        filters: dict[str, Any] | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Handle VECTOR_LIST action.

        Args:
            collection_id: The collection to list from.
            filters: Optional metadata filters.
            limit: Maximum number of items to return.
            offset: Number of items to skip.

        Returns:
            Tuple of (items, total).
        """
        knowledge_base_uuid, mode = await self._resolve_knowledge_base(execution_context, collection_id)
        if mode == 'full_text':
            return await self.text_store.list_chunks(execution_context, knowledge_base_uuid, filters, limit, offset)
        return await self.ap.vector_db_mgr.list_by_filter(
            execution_context=execution_context,
            knowledge_base_uuid=knowledge_base_uuid,
            filter=filters,
            limit=limit,
            offset=offset,
        )

    async def get_file_stream(
        self,
        execution_context: ExecutionContext,
        storage_path: str,
        *,
        plugin_id: str | None = None,
    ) -> bytes:
        """Handle GET_KNOWLEDEGE_FILE_STREAM action.

        Uses the storage manager abstraction to load file content,
        regardless of the underlying storage provider.
        """
        if storage_path.startswith('artifact:'):
            await self._validate_execution_context(execution_context)
            if not plugin_id:
                raise WorkspaceNotFoundError('Knowledge file not found')
            file_uuid = storage_path.removeprefix('artifact:')
            query = (
                sqlalchemy.select(persistence_rag.File)
                .join(
                    persistence_rag.KnowledgeBase,
                    sqlalchemy.and_(
                        persistence_rag.File.kb_id == persistence_rag.KnowledgeBase.uuid,
                        persistence_rag.File.workspace_uuid == persistence_rag.KnowledgeBase.workspace_uuid,
                    ),
                )
                .where(persistence_rag.File.workspace_uuid == execution_context.workspace_uuid)
                .where(persistence_rag.File.uuid == file_uuid)
                .where(persistence_rag.File.artifact_id.is_not(None))
                .where(persistence_rag.KnowledgeBase.knowledge_engine_plugin_id == plugin_id)
                .limit(1)
            )
            result = await self.ap.persistence_mgr.execute_async(query)
            file = result.first()
            if file is None:
                raise WorkspaceNotFoundError('Knowledge file not found')
            read = await self.ap.artifact_service.read_business(
                execution_context,
                file.artifact_id,
                holder_type='knowledge_file',
                holder_id=file.uuid,
                max_bytes=10 * 1024 * 1024,
            )
            # Do not return bytes if the KB engine/file binding changed during object-store IO.
            await self._validate_execution_context(execution_context)
            current = (await self.ap.persistence_mgr.execute_async(query)).first()
            if current is None or current.artifact_id != file.artifact_id:
                raise WorkspaceNotFoundError('Knowledge file not found')
            return read['content']
        # Validate storage_path to prevent path traversal
        decoded_path = unquote(storage_path).replace('\\', '/')
        decoded_segments = decoded_path.split('/')
        normalized = posixpath.normpath(decoded_path)
        if (
            not storage_path
            or '\x00' in decoded_path
            or normalized.startswith('/')
            or '..' in decoded_segments
            or '..' in normalized.split('/')
            or _WINDOWS_ABSOLUTE_PATH_PATTERN.match(normalized)
        ):
            raise ValueError('Invalid storage path')
        await self._validate_execution_context(execution_context)
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_rag.File.uuid)
            .where(persistence_rag.File.workspace_uuid == execution_context.workspace_uuid)
            .where(persistence_rag.File.file_name == normalized)
            .limit(1)
        )
        if result.first() is None:
            raise WorkspaceNotFoundError('Knowledge file not found')
        content_bytes = await self.ap.storage_mgr.load_scoped_object_key(
            execution_context,
            normalized,
            expected_owner_type='upload_document',
        )
        return content_bytes if content_bytes else b''
