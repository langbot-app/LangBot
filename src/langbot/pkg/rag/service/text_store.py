"""Workspace-scoped text chunks and full-text retrieval for Host-owned knowledge bases."""

from __future__ import annotations

import operator
from typing import Any

import sqlalchemy as sa

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase, KnowledgeDocument, KnowledgeTextChunk
from langbot.pkg.persistence.dialect import knowledge_search_query, upsert_insert
from langbot.pkg.vector.filter_utils import normalize_filter
from langbot.pkg.vector.vdbs.chroma_fts import build_fts_query, prepare_fts_text
from langbot.pkg.workspace.errors import WorkspaceNotFoundError

_documents = KnowledgeDocument.__table__
_chunks = KnowledgeTextChunk.__table__
_comparisons = {
    '$eq': operator.eq,
    '$ne': operator.ne,
    '$gt': operator.gt,
    '$gte': operator.ge,
    '$lt': operator.lt,
    '$lte': operator.le,
}


def _scope(table, workspace_uuid, kb_id):
    return sa.and_(table.c.workspace_uuid == workspace_uuid, table.c.kb_id == kb_id)


def _published_chunks(workspace_uuid, kb_id):
    # LangRAG upserts several batches before the Host confirms the whole file.
    # Expose them together on completion, never while processing or after failure.
    return sa.and_(
        _scope(_chunks, workspace_uuid, kb_id),
        sa.exists().where(
            File.workspace_uuid == workspace_uuid,
            File.kb_id == kb_id,
            File.uuid == _chunks.c.document_id,
            File.status == 'completed',
        ),
    )


def _filters(filters: dict | None) -> list:
    """Translate the canonical metadata predicates and LangRAG's adjacent-chunk lookup."""
    if not filters:
        return []
    if set(filters) == {'$and'}:
        if not isinstance(filters['$and'], list) or not all(isinstance(item, dict) for item in filters['$and']):
            raise ValueError('Expected a list of metadata filters')
        return [predicate for item in filters['$and'] for predicate in _filters(item)]
    if any(condition == {} for condition in filters.values()):
        raise ValueError('Filter operator expression must not be empty')
    predicates = []
    for field, op, value in normalize_filter(filters):
        if field.startswith('$'):
            raise ValueError(f'Unsupported filter: {field}')
        if op in ('$in', '$nin'):
            if not isinstance(value, list):
                raise ValueError(f'{op} requires a list')
            if not value:
                if op == '$in':
                    predicates.append(sa.false())
                continue
            sample = value[0]
        else:
            sample = value
        column = _chunks.c.attributes[field]
        if isinstance(sample, bool):
            column = column.as_boolean()
        elif isinstance(sample, (int, float)):
            column = column.as_float()
        elif isinstance(sample, str):
            column = column.as_string()
            if field == 'text':
                column = sa.func.coalesce(column, _chunks.c.text)
        else:
            raise ValueError('Metadata filters require scalar values')
        if op == '$in':
            predicates.append(column.in_(value))
        elif op == '$nin':
            predicates.append(column.not_in(value))
        else:
            predicates.append(_comparisons[op](column, value))
    return predicates


def _item(row, knowledge_base_uuid: str) -> dict[str, Any]:
    # Parent-child and QA strategies return a different passage from the text indexed.
    metadata = {'text': row.text, **row.attributes, '_langbot_knowledge_base_uuid': knowledge_base_uuid}
    return {'id': row.chunk_id, 'document': row.text, 'metadata': metadata}


class TextStore:
    """All operations receive a KB UUID resolved by the RAG runtime, never a plugin collection name."""

    def __init__(self, ap):
        self.db = ap.persistence_mgr

    async def upsert(
        self,
        execution_context: ExecutionContext,
        knowledge_base_uuid: str,
        ids: list[str],
        documents: list[str],
        metadata: list[dict],
    ) -> None:
        if len(ids) != len(documents) or len(metadata) != len(ids):
            raise ValueError('Text, ID and metadata batch lengths must match')
        if not ids:
            return
        if len(set(ids)) != len(ids):
            raise ValueError('Duplicate chunk ID in text batch')
        workspace_uuid = execution_context.workspace_uuid
        scope = {'workspace_uuid': workspace_uuid, 'kb_id': knowledge_base_uuid}
        docs = {}
        chunks = []
        for index, (chunk_id, text) in enumerate(zip(ids, documents, strict=True)):
            attrs = dict(metadata[index])
            document_id = attrs.get('file_id')
            if not isinstance(document_id, str) or not document_id:
                raise ValueError('Text chunks require a file_id')
            docs[document_id] = {**scope, 'document_id': document_id, 'name': attrs.get('document_name')}
            if attrs.get('text') == text:
                del attrs['text']
            chunks.append(
                {
                    **scope,
                    'chunk_id': chunk_id,
                    'document_id': document_id,
                    'position': attrs.get('chunk_index', attrs.get('parent_index', index)),
                    'text': text,
                    'attributes': attrs,
                    'indexed_text': prepare_fts_text(text),
                }
            )

        async with self.db.tenant_write_uow(workspace_uuid, operation='knowledge') as uow:
            # Serialize with the durable deletion fence, including callbacks from another Core.
            locked = await uow.execute(
                sa.update(KnowledgeBase)
                .where(
                    KnowledgeBase.workspace_uuid == workspace_uuid,
                    KnowledgeBase.uuid == knowledge_base_uuid,
                    KnowledgeBase.deleting.is_(False),
                )
                .values(uuid=KnowledgeBase.uuid)
            )
            if locked.rowcount != 1:
                raise WorkspaceNotFoundError('Knowledge base not found')
            # Reject stale callbacks after a file is completed, interrupted or deleted.
            files = await uow.execute(
                sa.select(File.uuid)
                .where(
                    File.workspace_uuid == workspace_uuid,
                    File.kb_id == knowledge_base_uuid,
                    File.uuid.in_(list(docs)),
                    File.status == 'processing',
                )
                .with_for_update()
            )
            if set(files.scalars()) != docs.keys():
                raise WorkspaceNotFoundError('Knowledge file not found or no longer processing')
            # The KB lock serializes this check with other upserts. Never move an
            # existing chunk to a different file or silently skip part of a batch.
            owners = await uow.execute(
                sa.select(_chunks.c.chunk_id, _chunks.c.document_id).where(
                    _scope(_chunks, workspace_uuid, knowledge_base_uuid), _chunks.c.chunk_id.in_(ids)
                )
            )
            incoming = {chunk['chunk_id']: chunk['document_id'] for chunk in chunks}
            if any(incoming[key] != owner for key, owner in owners):
                raise ValueError('Chunk ID already belongs to another file')
            insert = upsert_insert(self.db, _documents)
            await self.db.execute_async(
                insert.on_conflict_do_update(
                    index_elements=['workspace_uuid', 'kb_id', 'document_id'],
                    set_={'name': insert.excluded.name},
                ),
                list(docs.values()),
            )
            insert = upsert_insert(self.db, _chunks)
            await self.db.execute_async(
                insert.on_conflict_do_update(
                    index_elements=['workspace_uuid', 'kb_id', 'chunk_id'],
                    set_={key: insert.excluded[key] for key in ('position', 'text', 'attributes', 'indexed_text')},
                ),
                chunks,
            )

    async def search(self, execution_context, knowledge_base_uuid, query_text, top_k, filters=None) -> list[dict]:
        terms = build_fts_query(query_text)
        if not terms or top_k <= 0:
            return []
        workspace_uuid = execution_context.workspace_uuid
        query = (
            knowledge_search_query(self.db, _chunks, terms)
            .where(_published_chunks(workspace_uuid, knowledge_base_uuid), *_filters(filters))
            .limit(top_k)
        )
        async with self.db.tenant_uow(workspace_uuid):
            rows = (await self.db.execute_async(query)).all()
        if not rows:
            return []
        # Match the distance convention used by the existing full-text retriever.
        best, worst = rows[0].relevance, rows[-1].relevance
        results = []
        for row in rows:
            distance = (best - row.relevance) / (best - worst) if best > worst else 0.0
            metadata = _item(row, knowledge_base_uuid)['metadata']
            results.append({'id': row.chunk_id, 'distance': distance, 'metadata': metadata})
        return results

    async def list_chunks(self, execution_context, knowledge_base_uuid, filters=None, limit=20, offset=0):
        workspace_uuid = execution_context.workspace_uuid
        conditions = [_published_chunks(workspace_uuid, knowledge_base_uuid), *_filters(filters)]
        async with self.db.tenant_uow(workspace_uuid):
            total = (
                await self.db.execute_async(sa.select(sa.func.count()).select_from(_chunks).where(*conditions))
            ).scalar_one()
            query = (
                sa.select(_chunks.c.chunk_id, _chunks.c.text, _chunks.c.attributes)
                .where(*conditions)
                .order_by(_chunks.c.document_id, _chunks.c.position, _chunks.c.id)
                .limit(limit)
                .offset(offset)
            )
            return [_item(row, knowledge_base_uuid) for row in await self.db.execute_async(query)], total

    async def delete(self, execution_context, knowledge_base_uuid, file_ids=None, filters=None) -> int:
        workspace_uuid = execution_context.workspace_uuid
        conditions = [_chunks.c.document_id.in_(file_ids)] if file_ids else _filters(filters)
        if not conditions:
            return 0
        async with self.db.tenant_write_uow(workspace_uuid, operation='knowledge'):
            match = sa.and_(_scope(_chunks, workspace_uuid, knowledge_base_uuid), *conditions)
            # Never prune an unrelated document.
            affected = file_ids
            if not affected:
                affected = (
                    (await self.db.execute_async(sa.select(_chunks.c.document_id).distinct().where(match)))
                    .scalars()
                    .all()
                )
            deleted = await self.db.execute_async(_chunks.delete().where(match))
            has_chunks = sa.exists().where(
                _chunks.c.workspace_uuid == _documents.c.workspace_uuid,
                _chunks.c.kb_id == _documents.c.kb_id,
                _chunks.c.document_id == _documents.c.document_id,
            )
            await self.db.execute_async(
                _documents.delete().where(
                    _scope(_documents, workspace_uuid, knowledge_base_uuid),
                    _documents.c.document_id.in_(affected),
                    ~has_chunks,
                )
            )
            return deleted.rowcount
