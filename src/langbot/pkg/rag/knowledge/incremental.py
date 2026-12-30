"""Reuse immutable, already published LangRAG chunks instead of caching embedding results."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

import sqlalchemy as sa

from langbot.pkg.entity.persistence.model import EmbeddingModel, ModelProvider
from langbot.pkg.entity.persistence.rag import KnowledgeTextChunk as Chunk
from langbot.pkg.rag.service.text_store import SIGNATURE, draft_owner, published_scope

# Bound the extra IPC payload and the amount of work in a single publication.
MAX_CHUNKS = 16384


@dataclass
class Revision:
    generation: str
    signature: str | None
    retained: dict[str, int] | None = None
    total: int = 0


@dataclass
class RetiredChunks:
    ids: list[str]


async def embedding_signature(ap, context, kb):
    """Bind reused vectors to the embedding space, including same-UUID configuration changes."""
    model_id = (kb.creation_settings or {}).get('embedding_model_uuid')
    if (
        kb.retrieval_mode != 'hybrid'
        or not model_id
        or (kb.creation_settings or {}).get('index_type', 'chunk') != 'chunk'
    ):
        return None
    if not await ap.vector_db_mgr.supports_chunk_reuse():
        return None
    m, p = EmbeddingModel, ModelProvider
    query = (
        sa.select(m.uuid, m.name, m.extra_args, m.updated_at, p.uuid, p.requester, p.base_url, p.updated_at)
        .join(p, (m.provider_uuid == p.uuid) & (m.workspace_uuid == p.workspace_uuid))
        .where(m.workspace_uuid == context.workspace_uuid, m.uuid == model_id)
    )
    row = (await ap.persistence_mgr.execute_async(query)).first()
    if row is None:
        raise ValueError('Knowledge embedding model is unavailable')
    # A different Core may have updated the model in place since this process
    # loaded its requester. Never stamp a stale runtime with the new identity.
    model = await ap.model_mgr.get_embedding_model_by_uuid(context, model_id)
    entity = model.model_entity
    provider = model.provider.provider_entity
    if (entity.uuid, entity.name, entity.extra_args or {}, provider.uuid, provider.requester, provider.base_url) != (
        row[0],
        row[1],
        row[2] or {},
        row[4],
        row[5],
        row[6],
    ):
        raise ValueError('The active embedding model does not match the stored configuration')
    epoch = (kb.vector_index_state or {}).get('epoch')
    data = json.dumps([epoch, *row], default=str, sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()


async def previous_chunks(ap, context, kb, file, signature):
    """Offer only the current file's flat chunks whose physical vectors still exist."""
    if (
        not getattr(file, 'document_version', 0)
        or not file.index_generation
        or file.extension == 'pdf'
        or (kb.creation_settings or {}).get('index_type', 'chunk') != 'chunk'
        or (kb.retrieval_mode == 'hybrid' and not signature)
    ):
        return [], [], {}
    query = (
        sa.select(Chunk.chunk_id, Chunk.position, Chunk.text, Chunk.attributes)
        .where(published_scope(Chunk.__table__, context.workspace_uuid, kb.uuid), Chunk.document_id == file.uuid)
        .order_by(Chunk.position)
        .limit(MAX_CHUNKS + 1)
    )
    async with ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
        rows = (await uow.execute(query)).all()
    if not rows or len(rows) > MAX_CHUNKS:
        return [], [], {}
    if signature and rows[0].attributes.get(SIGNATURE) != signature:
        return [], [], {}
    ids = []
    for index, row in enumerate(rows):
        attrs = row.attributes
        if (
            row.position != index
            or attrs.get('chunk_index') != index
            or attrs.get('index_type') != 'chunk'
            or attrs.get('document_name') != (file.display_name or file.file_name)
            or 'section_index' in attrs
            or draft_owner(attrs.get('index_generation') or '') != file.uuid
        ):
            return [], [], {}
        ids.append(row.chunk_id)
    available = None
    if signature:
        available = await ap.vector_db_mgr.existing_chunks(context, kb.uuid, ids)
    manifest = []
    for row in rows:
        present = available is None or available.get(row.chunk_id) == row.attributes['index_generation']
        digest = hashlib.sha256(row.text.encode()).hexdigest() if present else ''
        manifest.append([digest, len(row.text)])
    return ids, manifest, {k[4:]: v for k, v in rows[0].attributes.items() if k.startswith('doc_')}


def reuse_plan(revision, result, ids, manifest):
    """Expand only disjoint ranges of known, available source rows. Older plugins return no ranges."""
    ranges = (result.get('metadata') or {}).get('reused_chunks')
    total = result.get('chunks_created')
    if ranges is None:
        if not ids or total is None:
            return
        # Older engines send all rows. If the range acknowledgement was
        # lost, refuse to replace a whole index with a partial batch.
        ranges = []
    if not isinstance(ranges, list) or not ids or type(total) is not int or total < 0:
        raise ValueError('Invalid incremental indexing result')
    keep = {}
    end = 0
    for span in ranges:
        if not isinstance(span, list) or len(span) != 3 or not all(type(n) is int for n in span):
            raise ValueError('Invalid chunk reuse range')
        source, target, count = span
        if source < 0 or target < end or count <= 0 or source + count > len(ids) or target + count > total:
            raise ValueError('Chunk reuse outside the document')
        for offset in range(count):
            key = ids[source + offset]
            if key in keep or not manifest[source + offset][0]:
                raise ValueError('Chunk is unavailable for reuse')
            keep[key] = target + offset
        end = target + count
    revision.retained = keep
    revision.total = total
