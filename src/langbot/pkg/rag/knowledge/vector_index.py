"""Enable/disable vectors for a Core-indexed LangRAG KB without touching file or chunk content."""

import asyncio
import time
import uuid

import sqlalchemy as sa

from langbot.pkg.api.application import capabilities
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase as KB, KnowledgeTextChunk as Chunk
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from langbot.pkg.rag.service.text_store import published_scope
from .settings import LANGRAG_PLUGIN_ID

# A vanished detached worker has no further write authority once a retry claims its token.
_LEASE_SECONDS = 300
_BATCH_SIZE = 32


class VectorIndexConflict(Exception):
    status_code = 409
    code = 'knowledge_vector_index_conflict'


def _scope(context, kb_id):
    return (KB.workspace_uuid == context.workspace_uuid, KB.uuid == kb_id, KB.deleting.is_(False))


async def _row(uow, context, kb_id, *, lock=False):
    scope = _scope(context, kb_id)
    if lock:
        # UPDATE also orders writers on SQLite, which does not support SELECT FOR UPDATE.
        await uow.execute(sa.update(KB).where(*scope).values(uuid=KB.uuid, updated_at=KB.updated_at))
    row = (await uow.execute(sa.select(KB.__table__).where(*scope))).first()
    if row is None:
        raise WorkspaceNotFoundError('Knowledge base not found')
    return row


async def lock_knowledge_base(uow, context, kb_id):
    """Lock initialization settings shared by vector changes and parsing preferences."""
    return await _row(uow, context, kb_id, lock=True)


def _status(row):
    state = row.vector_index_state or {}
    enabled = row.retrieval_mode in ('vector', 'hybrid', 'legacy')
    return {
        'status': state.get('status', 'idle'),
        'enabled': enabled,
        'target_enabled': state.get('target_enabled'),
        'embedding_model_uuid': state.get('model') or (row.creation_settings or {}).get('embedding_model_uuid'),
        'processed': state.get('processed', 0),
        'total': state.get('total', 0),
        'error': state.get('error'),
    }


def _expired(row):
    return row.vector_operation and time.time() - (row.vector_index_state or {}).get('heartbeat', 0) > _LEASE_SECONDS


async def status(ap, context, kb_id):
    async with ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
        row = await _row(uow, context, kb_id)
    if _expired(row):
        async with ap.persistence_mgr.tenant_write_uow(context.workspace_uuid, operation='knowledge') as uow:
            row = await _row(uow, context, kb_id, lock=True)
            if _expired(row):
                await _mark_failed(uow, context, kb_id, row)
                row = await _row(uow, context, kb_id)
    return _status(row)


async def _mark_failed(uow, context, kb_id, row):
    state = {
        **row.vector_index_state,
        'status': 'failed',
        'error': 'Vector index update did not finish. Retry to rebuild or clean up.',
    }
    await uow.execute(
        sa.update(KB).where(*_scope(context, kb_id)).values(vector_operation=None, vector_index_state=state)
    )


async def fail(ap, context, kb_id, token):
    db = ap.persistence_mgr
    try:
        async with db.tenant_write_uow(context.workspace_uuid, operation='knowledge') as uow:
            row = await _row(uow, context, kb_id, lock=True)
            if row.vector_operation != token:
                return
            if row.vector_index_state.get('target_enabled'):
                await ap.vector_db_mgr.delete_collection(context, kb_id)
                await uow.execute(sa.update(KB).where(*_scope(context, kb_id)).values(embedding_dimension=None))
            await _mark_failed(uow, context, kb_id, row)
    except WorkspaceNotFoundError:
        return
    except Exception:
        # A failed pgvector DELETE may also abort its SQL transaction. Record the retry
        # state in a fresh transaction once the failed cleanup has rolled back.
        ap.logger.warning('Failed to reclaim the incomplete vector index for %s; retry cleanup', kb_id)
        async with db.tenant_write_uow(context.workspace_uuid, operation='knowledge') as uow:
            row = await _row(uow, context, kb_id, lock=True)
            if row.vector_operation == token:
                await _mark_failed(uow, context, kb_id, row)


async def prepare(ap, context, kb_id, enabled, embedding_model_uuid=None):
    async with ap.persistence_mgr.tenant_write_uow(context.workspace_uuid, operation='knowledge') as uow:
        row = await _row(uow, context, kb_id, lock=True)
        if (
            row.knowledge_engine_plugin_id != LANGRAG_PLUGIN_ID
            or row.retrieval_mode not in ('full_text', 'hybrid')
            or getattr(ap.persistence_mgr, 'knowledge_full_text_available', True) is False
            or row.legacy_vector_collection
            or not row.initialized
        ):
            raise VectorIndexConflict(
                'Only initialized, Core-indexed LangRAG knowledge bases support vector index changes'
            )
        state = _status(row)
        if row.vector_operation and not _expired(row):
            if state['target_enabled'] == enabled and (
                not enabled or embedding_model_uuid == state['embedding_model_uuid']
            ):
                return state, None
            raise VectorIndexConflict('A vector index operation is already running')
        retry = bool(row.vector_operation) or state['status'] == 'failed'
        if not retry and enabled == state['enabled']:
            if enabled and embedding_model_uuid != state['embedding_model_uuid']:
                raise VectorIndexConflict('Disable the current vector index before switching models')
            return state, None
        if not ap.vector_db_mgr.enabled:
            raise ValueError('Enable a vector database in the instance configuration first')
        if enabled:
            if not isinstance(embedding_model_uuid, str) or not embedding_model_uuid.strip():
                raise ValueError('Select an embedding model')
            await capabilities.embedding_model(ap, context, embedding_model_uuid)
        pending = (
            sa.select(File.status)
            .where(
                File.workspace_uuid == context.workspace_uuid,
                File.kb_id == kb_id,
                File.status.in_(('pending', 'processing', 'interrupted')),
            )
            .order_by((File.status == 'interrupted').desc())
            .limit(1)
        )
        upload_status = (await uow.execute(pending)).scalar_one_or_none()
        if upload_status == 'interrupted':
            raise VectorIndexConflict('Remove interrupted uploads before changing the vector index')
        if upload_status:
            raise VectorIndexConflict('Wait for document ingestion to finish before changing the vector index')
        total = (
            (
                await uow.execute(
                    sa.select(sa.func.count())
                    .select_from(Chunk)
                    .where(published_scope(Chunk.__table__, context.workspace_uuid, kb_id))
                )
            ).scalar_one()
            if enabled
            else 0
        )
        token = str(uuid.uuid4())
        state = {
            'status': 'enabling' if enabled else 'disabling',
            'target_enabled': enabled,
            'model': embedding_model_uuid if enabled else None,
            'processed': 0,
            'total': total,
            'heartbeat': time.time(),
            'epoch': token,
        }
        # Route new reads to FTS before starting destructive collection cleanup.
        creation = dict(row.creation_settings or {})
        creation.pop('embedding_model_uuid', None)
        retrieval = {**(row.retrieval_settings or {}), 'search_type': 'full_text'}
        await uow.execute(
            sa.update(KB)
            .where(*_scope(context, kb_id))
            .values(
                retrieval_mode='full_text',
                creation_settings=creation,
                retrieval_settings=retrieval,
                vector_operation=token,
                vector_index_state=state,
            )
        )
        return _status(await _row(uow, context, kb_id)), token


async def _owned(uow, context, kb_id, token):
    row = await _row(uow, context, kb_id, lock=True)
    if row.vector_operation != token:
        raise VectorIndexConflict('This vector index operation no longer owns the knowledge base')
    return row


async def _embed_batch(ap, context, kb_id, token, model, texts):
    # A slow but live provider call still owns the operation. Refresh independently
    # of chunk progress; a stopped Core stops heartbeating and safely loses the fence.
    embedding = asyncio.create_task(capabilities.invoke_embedding(context, model, texts))
    try:
        while True:
            done, _ = await asyncio.wait({embedding}, timeout=_LEASE_SECONDS / 3)
            if done:
                return embedding.result()
            async with ap.persistence_mgr.tenant_write_uow(context.workspace_uuid, operation='knowledge') as uow:
                row = await _owned(uow, context, kb_id, token)
                await uow.execute(
                    sa.update(KB)
                    .where(*_scope(context, kb_id))
                    .values(vector_index_state={**row.vector_index_state, 'heartbeat': time.time()})
                )
    finally:
        embedding.cancel()
        await asyncio.gather(embedding, return_exceptions=True)


async def run(ap, context, kb_id, token):
    db = ap.persistence_mgr
    tenant = context.workspace_uuid
    try:
        # Always start clean: an earlier build/cleanup may have failed mid-batch.
        async with db.tenant_write_uow(tenant, operation='knowledge') as uow:
            row = await _owned(uow, context, kb_id, token)
            state = row.vector_index_state
            await ap.vector_db_mgr.delete_collection(context, kb_id)
            await uow.execute(sa.update(KB).where(*_scope(context, kb_id)).values(embedding_dimension=None))
        if state['target_enabled']:
            model = await capabilities.embedding_model(ap, context, state['model'])
            cursor = None
            while True:
                query = sa.select(Chunk.chunk_id, Chunk.document_id, Chunk.text, Chunk.attributes).where(
                    published_scope(Chunk.__table__, context.workspace_uuid, kb_id)
                )
                if cursor is not None:
                    query = query.where(Chunk.chunk_id > cursor)
                async with db.tenant_uow(tenant) as uow:
                    batch = (await uow.execute(query.order_by(Chunk.chunk_id).limit(_BATCH_SIZE))).all()
                if not batch:
                    break
                # Embedding can be slow. Never hold the tenant write lock across model inference.
                vectors = await _embed_batch(ap, context, kb_id, token, model, [r.text for r in batch])
                if len(vectors) != len(batch) or not all(vectors):
                    raise ValueError('Embedding provider returned an incomplete batch')
                async with db.tenant_write_uow(tenant, operation='knowledge') as uow:
                    row = await _owned(uow, context, kb_id, token)
                    await ap.rag_runtime_service.upsert_chunk_vectors(
                        context,
                        kb_id,
                        vectors,
                        [r.chunk_id for r in batch],
                        [(r.attributes or {}).get('index_generation') or r.document_id for r in batch],
                    )
                    state = {
                        **row.vector_index_state,
                        'processed': row.vector_index_state['processed'] + len(batch),
                        'heartbeat': time.time(),
                    }
                    await uow.execute(sa.update(KB).where(*_scope(context, kb_id)).values(vector_index_state=state))
                cursor = batch[-1].chunk_id
        async with db.tenant_write_uow(tenant, operation='knowledge') as uow:
            row = await _owned(uow, context, kb_id, token)
            state = row.vector_index_state
            if state['processed'] != state['total']:
                raise VectorIndexConflict('The chunk set changed while building the index')
            values = {}
            if state['target_enabled']:
                values.update(
                    retrieval_mode='hybrid',
                    creation_settings={**(row.creation_settings or {}), 'embedding_model_uuid': state['model']},
                    retrieval_settings={**(row.retrieval_settings or {}), 'search_type': 'hybrid'},
                )
            await uow.execute(
                sa.update(KB)
                .where(*_scope(context, kb_id))
                .values(
                    **values,
                    vector_operation=None,
                    vector_index_state={'epoch': token, 'processed': state['processed'], 'total': state['total']},
                )
            )
    except (Exception, asyncio.CancelledError):
        await fail(ap, context, kb_id, token)
        raise
