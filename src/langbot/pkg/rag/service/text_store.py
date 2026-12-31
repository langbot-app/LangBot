"""Workspace-scoped text chunks and full-text retrieval for Host-owned knowledge bases."""

from __future__ import annotations

import operator
import uuid
from typing import Any

import sqlalchemy as sa

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase, KnowledgeDocument, KnowledgeTextChunk
from langbot.pkg.persistence.dialect import knowledge_search_query, upsert_insert
from langbot.pkg.vector.filter_utils import normalize_filter
from langbot.pkg.vector.vdbs.chroma_fts import build_fts_query, prepare_fts_text
from langbot.pkg.workspace.errors import WorkspaceNotFoundError

SIGNATURE = '_langbot_embedding_signature'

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


# LangRAG upload identities are Host file UUIDs. Revision builds use a private
# namespace until their source revision and all chunk rows can be published together.
_DRAFT_PREFIX = 'edit:'
_UPLOAD_PREFIX = 'edit:upload:'


def draft_document_id(file_id: str) -> str:
    return f'{_DRAFT_PREFIX}{uuid.uuid4().hex}:{file_id}'


def upload_document_id(file_id: str) -> str:
    # Each upload owns a new file UUID. Its staging ID survives a worker restart.
    return _UPLOAD_PREFIX + file_id


def upload_owner(document_id: str) -> str | None:
    return document_id.removeprefix(_UPLOAD_PREFIX) if document_id.startswith(_UPLOAD_PREFIX) else None


def draft_owner(document_id: str) -> str | None:
    if not document_id.startswith(_DRAFT_PREFIX):
        return None
    if owner := upload_owner(document_id):
        return owner
    nonce, separator, file_id = document_id[len(_DRAFT_PREFIX) :].partition(':')
    return file_id if separator and len(nonce) == 32 and file_id else None


def published_scope(table, workspace_uuid, kb_id):
    # Only a current, completed Host file makes a generation visible. Removing
    # its file row must also hide chunks awaiting deferred cleanup.
    return sa.and_(
        _scope(table, workspace_uuid, kb_id),
        ~table.c.document_id.startswith(_DRAFT_PREFIX),
        sa.exists().where(
            File.workspace_uuid == workspace_uuid,
            File.kb_id == kb_id,
            File.uuid == table.c.document_id,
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


def _published_generation():
    # Project the logical publication in the same snapshot as the physical
    # rows. An older LangRAG computes neighbors from this token and position.
    return (
        sa.select(File.index_generation)
        .where(
            File.workspace_uuid == _chunks.c.workspace_uuid,
            File.kb_id == _chunks.c.kb_id,
            File.uuid == _chunks.c.document_id,
        )
        .correlate(_chunks)
        .scalar_subquery()
        .label('publication')
    )


def _item(row, knowledge_base_uuid: str, *, neighbor_ids=False) -> dict[str, Any]:
    # Parent-child and QA strategies return a different passage from the text indexed.
    metadata = {'text': row.text, **row.attributes, '_langbot_knowledge_base_uuid': knowledge_base_uuid}
    metadata.pop(SIGNATURE, None)
    key = row.chunk_id
    if row.publication and metadata.get('index_type') == 'chunk' and metadata.get('index_generation'):
        metadata['index_generation'] = row.publication
        if neighbor_ids and type(metadata.get('chunk_index')) is int:
            key = f'{row.publication}_{metadata["chunk_index"]}'
    return {'id': key, 'document': row.text, 'metadata': metadata}


async def require_processing_uploads(uow, workspace_uuid, knowledge_base_uuid, uploads):
    """Reject late LangRAG batches after failure or removal under the caller's KB lock."""
    if uploads:
        files = await uow.execute(
            sa.select(File.uuid)
            .where(
                File.workspace_uuid == workspace_uuid,
                File.kb_id == knowledge_base_uuid,
                File.uuid.in_(uploads),
                File.status == 'processing',
            )
            .with_for_update()
        )
        if set(files.scalars()) != uploads:
            raise WorkspaceNotFoundError('Knowledge file not found or no longer processing')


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
            attrs.pop(SIGNATURE, None)
            document_id = attrs.get('file_id')
            if not isinstance(document_id, str) or not document_id:
                raise ValueError('Text chunks require a file_id')
            if owner := draft_owner(document_id):
                attrs.update(file_id=owner, document_id=owner, index_generation=document_id)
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
                .values(uuid=KnowledgeBase.uuid, updated_at=KnowledgeBase.updated_at)
            )
            if locked.rowcount != 1:
                raise WorkspaceNotFoundError('Knowledge base not found')
            # An upload must still belong to a processing file. An edit may
            # stage a new Markdown document before its first file row exists.
            uploads = {upload_owner(doc) or doc for doc in docs if upload_owner(doc) or not draft_owner(doc)}
            await require_processing_uploads(uow, workspace_uuid, knowledge_base_uuid, uploads)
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
            .add_columns(_published_generation())
            .where(published_scope(_chunks, workspace_uuid, knowledge_base_uuid), *_filters(filters))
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

    async def list_chunks(
        self, execution_context, knowledge_base_uuid, filters=None, limit=20, offset=0, *, neighbor_ids=False
    ):
        workspace_uuid = execution_context.workspace_uuid
        conditions = [published_scope(_chunks, workspace_uuid, knowledge_base_uuid), *_filters(filters)]
        async with self.db.tenant_uow(workspace_uuid):
            total = (
                await self.db.execute_async(sa.select(sa.func.count()).select_from(_chunks).where(*conditions))
            ).scalar_one()
            query = (
                sa.select(_chunks.c.chunk_id, _chunks.c.text, _chunks.c.attributes, _published_generation())
                .where(*conditions)
                .order_by(_chunks.c.document_id, _chunks.c.position, _chunks.c.id)
                .limit(limit)
                .offset(offset)
            )
            return [
                _item(row, knowledge_base_uuid, neighbor_ids=neighbor_ids) for row in await self.db.execute_async(query)
            ], total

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
        readable = sa.exists().where(
            KnowledgeBase.workspace_uuid == workspace_uuid,
            KnowledgeBase.uuid == knowledge_base_uuid,
            KnowledgeBase.retrieval_mode.in_(('full_text', 'hybrid')),
            KnowledgeBase.initialized.is_(True),
            KnowledgeBase.deleting.is_(False),
        )
        scope = sa.and_(published_scope(_chunks, workspace_uuid, knowledge_base_uuid), readable)
        async with self.db.tenant_uow(workspace_uuid) as uow:
            row_id = sa.func.min(_chunks.c.id)
            page_offset = offset
            anchor_columns = []
            if chunk_id is not None:
                # Publication can retire or move the hit between statements. Resolve the hit,
                # its ordinal and its neighbors in the same statement snapshot.
                anchor = (
                    sa.select(_chunks.c.document_id, _chunks.c.position)
                    .where(scope, _chunks.c.chunk_id == chunk_id)
                    .cte()
                )
                scope = sa.and_(
                    _scope(_chunks, workspace_uuid, knowledge_base_uuid),
                    _chunks.c.document_id == sa.select(anchor.c.document_id).scalar_subquery(),
                )
                # QA generation can skip source positions. Count real passages, not index values.
                preceding = (
                    sa.select(sa.func.count(sa.distinct(_chunks.c.position)).label('before'))
                    .where(scope, _chunks.c.position < sa.select(anchor.c.position).scalar_subquery())
                    .cte()
                )
                before = preceding.c.before
                page_offset = sa.select(sa.case((before > window, before - window), else_=0)).scalar_subquery()
                limit = 2 * window + 1
                anchor_columns = [_chunks.c.document_id, sa.select(before).scalar_subquery().label('before')]
                # Keep the exact hit ID even when several children or QA pairs share its position.
                hit_id = sa.case((_chunks.c.chunk_id == chunk_id, _chunks.c.id))
                row_id = sa.func.coalesce(sa.func.min(hit_id), row_id)
            else:
                scope = sa.and_(scope, _chunks.c.document_id == document_id)

            page = (
                sa.select(row_id.label('row_id'))
                .where(scope)
                .group_by(_chunks.c.position)
                .order_by(_chunks.c.position)
                .offset(page_offset)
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
                    sa.select(
                        _chunks.c.chunk_id,
                        _chunks.c.position,
                        sa.func.substr(source, start, chars + 1),
                        *anchor_columns,
                    )
                    .join(page, page.c.row_id == _chunks.c.id)
                    .order_by(_chunks.c.position)
                )
            ).all()
            if not rows:
                # An empty Markdown source and an exhausted page are valid,
                # but a removed file or withdrawn generation is not.
                document = sa.select(_documents.c.document_id).where(
                    published_scope(_documents, workspace_uuid, knowledge_base_uuid),
                    readable,
                    _documents.c.document_id == document_id,
                )
                if chunk_id is not None or (await uow.execute(document)).first() is None:
                    raise WorkspaceNotFoundError('Knowledge passage not found')

        if chunk_id is not None:
            document_id = rows[0].document_id
            # Near the start, missing predecessors must not turn into extra successors.
            limit = min(window, rows[0].before) + 1 + window
            next_offset = rows[0].before + 1 + window
        else:
            next_offset = offset + limit
        items = []
        for stored_id, index, text, *_ in rows[:limit]:
            item = {'chunk_id': stored_id, 'position': index, 'text': text[:chars]}
            if len(text) > chars:
                item['next_text_offset'] = text_offset + chars
            items.append(item)
        return {
            'document_id': document_id,
            'items': items,
            'next_offset': next_offset if len(rows) > limit else None,
        }

    async def get_by_ids(self, execution_context, knowledge_base_uuid, ids, filters=None) -> dict[str, dict]:
        chunks, _ = await self.search_candidates(execution_context, knowledge_base_uuid, ids, filters)
        return chunks

    async def search_candidates(
        self, execution_context, knowledge_base_uuid, ids, filters, *, query_text='', limit=0
    ) -> tuple[dict[str, dict], list[str]]:
        """Hydrate vector IDs and rank full-text hits against the same published rows."""
        workspace_uuid = execution_context.workspace_uuid
        scope = (published_scope(_chunks, workspace_uuid, knowledge_base_uuid), *_filters(filters))
        query = sa.select(_chunks.c.chunk_id, _chunks.c.text, _chunks.c.attributes).where(
            *scope, _chunks.c.chunk_id.in_(ids)
        )
        terms = build_fts_query(query_text) if limit else ''
        if terms:
            # Two SELECTs can straddle a publication even in one READ COMMITTED transaction.
            # Limit the text branch independently, then restore its rank and tie order after UNION ALL.
            text = (
                knowledge_search_query(self.db, _chunks, terms)
                .add_columns(_chunks.c.id, _published_generation())
                .where(*scope)
                .limit(limit)
            )
            candidates = (
                query.add_columns(sa.null().label('relevance'), _chunks.c.id, _published_generation())
                .union_all(sa.select(text.subquery()))
                .subquery()
            )
            query = sa.select(candidates).order_by(candidates.c.relevance.desc().nulls_last(), candidates.c.id)
        else:
            query = query.add_columns(_published_generation())
        async with self.db.tenant_uow(workspace_uuid):
            rows = (await self.db.execute_async(query)).all()
        return (
            {row.chunk_id: _item(row, knowledge_base_uuid) for row in rows},
            [row.chunk_id for row in rows if terms and row.relevance is not None],
        )

    async def _retain_chunks(self, scope, file_id, generation, retained, total):
        """Check exact coverage under the publication lock before touching any live row."""
        rows = (
            await self.db.execute_async(
                sa.select(_chunks.c.id, _chunks.c.chunk_id, _chunks.c.position, _chunks.c.document_id).where(
                    scope, _chunks.c.document_id.in_([file_id, generation])
                )
            )
        ).all()
        positions = set()
        moves = {}
        retired = []
        found = 0
        for row in rows:
            if row.document_id == generation:
                position = row.position
            elif row.chunk_id in retained:
                found += 1
                position = retained[row.chunk_id]
                if position != row.position:
                    moves[row.id] = position
            else:
                retired.append(row.chunk_id)
                continue
            if position < 0 or position >= total or position in positions:
                raise ValueError('Duplicate or invalid position in incremental index')
            positions.add(position)
        if len(positions) != total or found != len(retained):
            raise ValueError('Incomplete incremental index')
        live = sa.and_(scope, _chunks.c.document_id == file_id)
        for start in range(0, len(retired), 512):
            await self.db.execute_async(
                _chunks.delete().where(live, _chunks.c.chunk_id.in_(retired[start : start + 512]))
            )
        # An insertion can shift unchanged passages. Keep their row IDs, text and vectors.
        shifted = list(moves)
        for start in range(0, len(shifted), 512):
            data = (
                await self.db.execute_async(
                    sa.select(_chunks.c.id, _chunks.c.attributes).where(
                        live, _chunks.c.id.in_(shifted[start : start + 512])
                    )
                )
            ).all()
            await self.db.execute_async(
                _chunks.update()
                .where(live, _chunks.c.id == sa.bindparam('row_key'))
                .values(position=sa.bindparam('new_position'), attributes=sa.bindparam('new_metadata')),
                [
                    dict(
                        row_key=r.id,
                        new_position=moves[r.id],
                        new_metadata={**r.attributes, 'chunk_index': moves[r.id]},
                    )
                    for r in data
                ],
            )
        return retired

    async def publish_draft(self, execution_context, kb_id, file_id, generation, name, *, revision=None):
        """Swap the chunks in the caller's revision CAS transaction, retaining the public document ID."""
        if draft_owner(generation) != file_id:
            raise ValueError('Invalid knowledge document generation')
        workspace_uuid = execution_context.workspace_uuid
        scope = {'workspace_uuid': workspace_uuid, 'kb_id': kb_id}
        insert = upsert_insert(self.db, _documents).values(**scope, document_id=file_id, name=name)
        await self.db.execute_async(
            insert.on_conflict_do_update(index_elements=['workspace_uuid', 'kb_id', 'document_id'], set_={'name': name})
        )
        chunk_scope = _scope(_chunks, workspace_uuid, kb_id)
        delete = _chunks.delete().where(chunk_scope, _chunks.c.document_id == file_id)
        retired = None
        if revision is not None and revision.retained is not None:
            retired = await self._retain_chunks(chunk_scope, file_id, generation, revision.retained, revision.total)
        elif revision is not None and revision.signature:
            retired = list((await self.db.execute_async(delete.returning(_chunks.c.chunk_id))).scalars())
        else:
            await self.db.execute_async(delete)
        await self.db.execute_async(
            _chunks.update().where(chunk_scope, _chunks.c.document_id == generation).values(document_id=file_id)
        )
        if revision is not None and revision.signature:
            # One Host-owned model fingerprint per document. No copies of the vectors.
            first = (
                await self.db.execute_async(
                    sa.select(_chunks.c.id, _chunks.c.attributes)
                    .where(chunk_scope, _chunks.c.document_id == file_id, _chunks.c.position == 0)
                    .limit(1)
                )
            ).first()
            if first and first.attributes.get(SIGNATURE) != revision.signature:
                await self.db.execute_async(
                    _chunks.update()
                    .where(chunk_scope, _chunks.c.id == first.id)
                    .values(attributes={**first.attributes, SIGNATURE: revision.signature})
                )
        await self.delete_document(execution_context, kb_id, generation)
        return retired

    async def delete_document(self, execution_context, kb_id, document_id):
        # The document FK cascades to its chunks and the SQLite FTS delete trigger.
        await self.db.execute_async(
            _documents.delete().where(
                _scope(_documents, execution_context.workspace_uuid, kb_id), _documents.c.document_id == document_id
            )
        )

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
