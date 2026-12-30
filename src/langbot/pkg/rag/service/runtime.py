from __future__ import annotations

import contextlib
import posixpath
import re
import uuid
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

import sqlalchemy

from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.persistence import rag as persistence_rag
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from langbot.pkg.rag.service.text_store import TextStore, draft_owner, require_processing_uploads
from langbot.pkg.vector.vdb import rrf_fuse
from langbot.pkg.workspace.errors import WorkspaceNotFoundError

if TYPE_CHECKING:
    from langbot.pkg.core import app


_WINDOWS_ABSOLUTE_PATH_PATTERN = re.compile(r'^[A-Za-z]:/')


def _file_filter(value) -> list[str] | None:
    """Only positive, exact file selections can be mapped to physical generations."""
    if isinstance(value, dict) and set(value) == {'$eq'}:
        value = value['$eq']
    if isinstance(value, str) and value:
        return [value]
    if isinstance(value, dict) and set(value) == {'$in'}:
        ids = value['$in']
        if isinstance(ids, list) and all(isinstance(key, str) and key for key in ids):
            return ids
    return None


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
        """Resolve the Workspace-owned KB and storage mode from trusted state.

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
        *,
        plugin_id: str | None = None,
    ) -> None:
        """Store text in the business database, leaving pre-migration collections untouched."""
        kb, mode = await self._resolve_knowledge_base(execution_context, collection_id, for_write=True)
        if vectors is not None and len(vectors) != len(ids):
            raise ValueError('vectors and ids must have the same length')
        if metadata is not None and len(metadata) != len(ids):
            raise ValueError('metadata and ids must have the same length')
        if documents is not None and len(documents) != len(ids):
            raise ValueError('documents and ids must have the same length')
        if mode == 'full_text' and vectors is not None:
            raise ValueError('A text-only knowledge base cannot store embeddings')
        if mode in ('full_text', 'hybrid') and (documents is None or metadata is None):
            raise ValueError('Text indexing requires documents and file metadata')
        if mode != 'full_text' and vectors is None:
            raise ValueError('This knowledge base requires embeddings')
        metadatas = metadata if metadata is not None else [{} for _ in ids]
        text_index = mode in ('full_text', 'hybrid')
        transaction = (
            self.ap.persistence_mgr.tenant_write_uow(execution_context.workspace_uuid, operation='knowledge')
            if text_index or plugin_id == LANGRAG_PLUGIN_ID
            else contextlib.nullcontext()
        )
        async with transaction as uow:
            if uow is not None:
                await self._lock_chunk_writes(uow, execution_context, kb, mode)
            if not text_index:
                if plugin_id == LANGRAG_PLUGIN_ID:
                    # Legacy LangRAG writes live vectors directly. A late batch
                    # must not restore vectors after failed-file cleanup.
                    await require_processing_uploads(
                        uow, execution_context.workspace_uuid, kb, {m.get('file_id') for m in metadatas}
                    )
                await self.ap.vector_db_mgr.upsert(
                    execution_context=execution_context,
                    knowledge_base_uuid=kb,
                    vectors=vectors,
                    ids=ids,
                    metadata=metadatas,
                    documents=documents,
                )
                return
            # Validate ownership and stage text first. The SQL transaction rolls
            # back on a vector write failure; orphan vectors are invisible to reads.
            await self.text_store.upsert(execution_context, kb, ids, documents, metadatas)
            if mode == 'hybrid':
                await self.upsert_chunk_vectors(execution_context, kb, vectors, ids, [m['file_id'] for m in metadatas])

    async def upsert_chunk_vectors(self, execution_context, kb, vectors, ids, file_ids):
        # Qdrant requires UUID keys. Only store identities; Core hydrates the text.
        await self.ap.vector_db_mgr.upsert(
            execution_context=execution_context,
            knowledge_base_uuid=kb,
            vectors=vectors,
            ids=[str(uuid.uuid5(uuid.NAMESPACE_URL, key)) for key in ids],
            metadata=[{'uuid': key, 'file_id': file_id} for key, file_id in zip(ids, file_ids, strict=True)],
        )

    async def _lock_chunk_writes(self, uow, context, kb_id, mode):
        from langbot.pkg.rag.knowledge.vector_index import VectorIndexConflict

        kb = persistence_rag.KnowledgeBase
        result = await uow.execute(
            sqlalchemy.update(kb)
            .where(
                kb.workspace_uuid == context.workspace_uuid,
                kb.uuid == kb_id,
                kb.vector_operation.is_(None),
                kb.deleting.is_(False),
                kb.retrieval_mode == mode,
            )
            .values(uuid=kb.uuid, updated_at=kb.updated_at)
        )
        if result.rowcount != 1:
            raise VectorIndexConflict('The knowledge base index is changing. Retry the document operation.')

    async def _vector_file_ids(self, execution_context, kb, file_ids):
        """Vector backends address each physical generation; callers address stable Host files."""
        file = persistence_rag.File
        query = sqlalchemy.select(file.uuid, file.index_generation).where(
            file.workspace_uuid == execution_context.workspace_uuid,
            file.kb_id == kb,
            file.uuid.in_(file_ids),
            file.index_generation.is_not(None),
        )
        async with self.ap.persistence_mgr.tenant_uow(execution_context.workspace_uuid) as uow:
            active = dict((await uow.execute(query)).all())
        return [active.get(file_id, file_id) for file_id in file_ids]

    async def _physical_generations(self, context, kb, file_ids):
        """A live document may retain vectors created by several earlier builds."""
        latest = await self._vector_file_ids(context, kb, file_ids)
        chunks = persistence_rag.KnowledgeTextChunk
        query = (
            sqlalchemy.select(chunks.attributes['index_generation'].as_string())
            .distinct()
            .where(
                chunks.workspace_uuid == context.workspace_uuid, chunks.kb_id == kb, chunks.document_id.in_(file_ids)
            )
        )
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            physical = (await uow.execute(query)).scalars().all()
        return list(dict.fromkeys([*latest, *(g for g in physical if g and draft_owner(g) in file_ids)]))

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
        """Use the Host index for new collections, including vector-only backends."""
        kb, mode = await self._resolve_knowledge_base(execution_context, collection_id)
        if mode in ('full_text', 'hybrid'):
            if top_k <= 0:
                return []
            if mode == 'full_text' or search_type == 'full_text':
                return await self.text_store.search(execution_context, kb, query_text, top_k, filters)
        else:
            return await self.ap.vector_db_mgr.search(
                execution_context=execution_context,
                knowledge_base_uuid=kb,
                query_vector=query_vector,
                limit=top_k,
                filter=filters,
                search_type=search_type,
                query_text=query_text,
                vector_weight=vector_weight,
            )
        if search_type not in ('vector', 'hybrid') or not query_vector:
            raise ValueError('Vector and hybrid searches require a query vector')
        weight = 0.5 if vector_weight is None else vector_weight
        if not 0 <= weight <= 1:
            raise ValueError('vector_weight must be between 0 and 1')
        if search_type == 'hybrid' and weight == 0:
            return await self.text_store.search(execution_context, kb, query_text, top_k, filters)

        hybrid = search_type == 'hybrid' and weight < 1
        limit = max(top_k * 3, 20) if hybrid or filters else top_k
        vector_filter = None
        selected = _file_filter(filters.get('file_id')) if filters else None
        if selected == []:
            return []
        if selected:
            physical = await self._physical_generations(execution_context, kb, selected)
            vector_filter = {'file_id': physical[0] if len(physical) == 1 else {'$in': physical}}
        requested = limit
        retried_publication = False
        while True:
            hits = await self.ap.vector_db_mgr.search(
                execution_context=execution_context,
                knowledge_base_uuid=kb,
                query_vector=query_vector,
                limit=requested,
                filter=vector_filter,
            )
            # A pending revision or failed dual write may leave its vectors ahead of live results.
            # Only hydrate visible SQL rows; increase the candidate set when these would crowd it out.
            ids = [hit['metadata']['uuid'] for hit in hits]
            if hybrid:
                chunks, text_ids = await self.text_store.search_candidates(
                    execution_context, kb, ids, filters, query_text=query_text, limit=limit
                )
            else:
                chunks = await self.text_store.get_by_ids(execution_context, kb, ids, filters)
            if selected and not retried_publication:
                current = await self._vector_file_ids(execution_context, kb, selected)
                if any(generation not in physical for generation in current):
                    # A publication between resolving the filter and hydrating the
                    # hits may hide the changed chunk from the candidate set.
                    physical = await self._physical_generations(execution_context, kb, selected)
                    vector_filter = {'file_id': physical[0] if len(physical) == 1 else {'$in': physical}}
                    requested = limit
                    retried_publication = True
                    continue
            vector_ids = [key for key in ids if key in chunks]
            if len(vector_ids) >= limit or len(hits) < requested or requested >= 16384:
                break
            requested = min(16384, requested * 2)
        if not hybrid:
            return [
                {'id': key, 'distance': hit['distance'], 'metadata': chunks[key]['metadata']}
                for key, hit in zip(ids, hits)
                if key in chunks
            ][:top_k]

        ranked = rrf_fuse([vector_ids, text_ids], top_k, [weight, 1 - weight])
        if not ranked:
            return []
        best, worst = ranked[0][1], ranked[-1][1]
        return [
            {
                'id': key,
                'metadata': chunks[key]['metadata'],
                'distance': (best - score) / (best - worst) if best > worst else 0.0,
            }
            for key, score in ranked
        ]

    async def vector_delete(
        self,
        execution_context: ExecutionContext,
        collection_id: str,
        file_ids: list[str] | None = None,
        filters: dict[str, Any] | None = None,
        *,
        plugin_id: str | None = None,
    ) -> int:
        """Delete through the same storage path used for ingestion."""
        kb, mode = await self._resolve_knowledge_base(execution_context, collection_id)
        if not file_ids and not filters:
            return 0
        if mode not in ('full_text', 'hybrid'):
            return await self._delete_vectors(execution_context, kb, mode, file_ids, filters)
        async with self.ap.persistence_mgr.tenant_write_uow(
            execution_context.workspace_uuid, operation='knowledge'
        ) as uow:
            await self._lock_chunk_writes(uow, execution_context, kb, mode)
            # LangRAG echoes the physical generation during delete_document.
            # A filter-based vector operation is an independent deletion.
            generation_callback = plugin_id == LANGRAG_PLUGIN_ID and len(file_ids or ()) == 1 and not filters
            if mode == 'hybrid' and not file_ids:
                file_ids = _file_filter(filters['file_id']) if set(filters) == {'file_id'} else None
                if file_ids is None:
                    raise ValueError('Vector-enabled Host collections require a positive file_id deletion filter')
                if not file_ids:
                    return 0
                filters = None
            if file_ids and (plugin_id == LANGRAG_PLUGIN_ID or any(draft_owner(key) for key in file_ids)):
                # Only the generation named when the delete was dispatched may
                # be retired. A pre-upgrade request names the public ID instead.
                logical = [draft_owner(key) or key for key in file_ids]
                current = await self._vector_file_ids(execution_context, kb, logical)
                if current != file_ids:
                    raise WorkspaceNotFoundError('Knowledge document generation has changed')
                if generation_callback and draft_owner(file_ids[0]):
                    # Validate the generation, but keep published rows until
                    # Core receives the reply. A lost reply leaves a live file.
                    return 0
                file_ids = logical
            return await self._delete_vectors(execution_context, kb, mode, file_ids, filters)

    async def _delete_vectors(self, execution_context, kb, mode, file_ids, filters):
        if mode == 'full_text':
            return await self.text_store.delete(execution_context, kb, file_ids, filters)
        if file_ids:
            physical = (
                await self._physical_generations(execution_context, kb, file_ids) if mode == 'hybrid' else file_ids
            )
            await self.ap.vector_db_mgr.delete_by_file_id(
                execution_context=execution_context, knowledge_base_uuid=kb, file_ids=physical
            )
            count = len(file_ids)
        else:
            count = await self.ap.vector_db_mgr.delete_by_filter(
                execution_context=execution_context, knowledge_base_uuid=kb, filter=filters
            )
        if mode == 'hybrid':
            return await self.text_store.delete(execution_context, kb, file_ids, filters)
        return count

    async def vector_list(
        self,
        execution_context: ExecutionContext,
        collection_id: str,
        filters: dict[str, Any] | None = None,
        limit: int = 20,
        offset: int = 0,
        *,
        plugin_id: str | None = None,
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
        if mode in ('full_text', 'hybrid'):
            # Old engines match neighbors by generation + position. Only the
            # LangRAG positional lookup receives aliases. Ordinary listings and
            # search hits keep the stable physical IDs used by read_passages.
            terms = (filters or {}).get('$and', [filters or {}])
            neighbor_ids = (
                plugin_id == LANGRAG_PLUGIN_ID
                and isinstance(terms, list)
                and any(isinstance(term, dict) and isinstance(term.get('file_id'), str) for term in terms)
                and any(
                    isinstance(term, dict)
                    and isinstance(term.get('chunk_index'), dict)
                    and '$in' in term['chunk_index']
                    for term in terms
                )
            )
            return await self.text_store.list_chunks(
                execution_context, knowledge_base_uuid, filters, limit, offset, neighbor_ids=neighbor_ids
            )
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
