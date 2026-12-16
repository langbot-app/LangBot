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

    async def read_passages(
        self,
        execution_context: ExecutionContext,
        knowledge_base_uuid: str,
        *,
        chunk_id: str | None = None,
        document_id: str | None = None,
        window: int = 1,
        offset: int = 0,
        limit: int = 5,
        text_offset: int = 0,
    ) -> dict[str, Any]:
        """Read an ordered page or the source passages around a search hit."""
        if (chunk_id is None) == (document_id is None):
            raise ValueError('Provide one chunk_id or document_id')
        if not 0 <= window <= 3 or not 1 <= limit <= 10 or offset < 0 or text_offset < 0:
            raise ValueError('Invalid passage range')

        workspace_uuid = execution_context.workspace_uuid
        scope = sa.and_(
            _published_chunks(workspace_uuid, knowledge_base_uuid),
            sa.exists().where(
                KnowledgeBase.workspace_uuid == workspace_uuid,
                KnowledgeBase.uuid == knowledge_base_uuid,
                KnowledgeBase.retrieval_mode == 'full_text',
                KnowledgeBase.initialized.is_(True),
                KnowledgeBase.deleting.is_(False),
            ),
        )
        async with self.db.tenant_uow(workspace_uuid) as uow:
            row_id = sa.func.min(_chunks.c.id)
            if chunk_id is not None:
                anchor = (
                    await uow.execute(
                        sa.select(_chunks.c.document_id, _chunks.c.position).where(
                            scope, _chunks.c.chunk_id == chunk_id
                        )
                    )
                ).one_or_none()
                if anchor is None:
                    raise WorkspaceNotFoundError('Knowledge passage not found')
                document_id, position = anchor
                # Keep the exact hit ID even when several children or QA pairs share its position.
                hit_id = sa.case((_chunks.c.chunk_id == chunk_id, _chunks.c.id))
                row_id = sa.func.coalesce(sa.func.min(hit_id), row_id)

            scope = sa.and_(scope, _chunks.c.document_id == document_id)
            if chunk_id is not None:
                # QA generation can skip source positions. Count real passages, not index values.
                before = (
                    await uow.execute(
                        sa.select(sa.func.count(sa.distinct(_chunks.c.position))).where(
                            scope, _chunks.c.position < position
                        )
                    )
                ).scalar_one()
                offset = max(0, before - window)
                limit = before - offset + 1 + window

            page = (
                sa.select(row_id.label('row_id'))
                .where(scope)
                .group_by(_chunks.c.position)
                .order_by(_chunks.c.position)
                .offset(offset)
                .limit(limit + 1)
                .subquery()
            )
            source = sa.func.coalesce(
                _chunks.c.attributes['source_chunk'].as_string(),
                _chunks.c.attributes['text'].as_string(),
                _chunks.c.text,
            )
            chars = 4096
            start = min(text_offset + 1, 2**31 - 1)
            rows = (
                await uow.execute(
                    sa.select(_chunks.c.chunk_id, _chunks.c.position, sa.func.substr(source, start, chars + 1))
                    .join(page, page.c.row_id == _chunks.c.id)
                    .order_by(_chunks.c.position)
                )
            ).all()
            if not rows:
                # An exhausted page is valid only for a document that is still readable.
                if not offset or not (await uow.execute(sa.select(sa.exists().where(scope)))).scalar_one():
                    raise WorkspaceNotFoundError('Knowledge passage not found')

        items = []
        for stored_id, index, text in rows[:limit]:
            item = {'chunk_id': stored_id, 'position': index, 'text': text[:chars]}
            if len(text) > chars:
                item['next_text_offset'] = text_offset + chars
            items.append(item)
        return {
            'document_id': document_id,
            'items': items,
            'next_offset': offset + limit if len(rows) > limit else None,
        }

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
