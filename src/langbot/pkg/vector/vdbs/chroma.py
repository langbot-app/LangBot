from __future__ import annotations

import asyncio
import os
from typing import Any

import chromadb
import chromadb.errors
from chromadb import PersistentClient

from langbot.pkg.core import app
from langbot.pkg.vector.filter_utils import normalize_filter
from langbot.pkg.vector.vdb import (
    SearchType,
    VectorDatabase,
    remember_bounded_mapping,
    runtime_cache_limit,
)
from langbot.pkg.vector.vdbs.chroma_fts import SQLiteFTSIndex, build_fts_query

# RRF smoothing constant (standard value from the literature)
_RRF_K = 60
_FTS_DB_FILENAME = 'fulltext_fts5.sqlite3'
_FTS_BACKFILL_BATCH = 1000


def _build_chroma_where(raw: dict[str, Any] | None) -> tuple[dict[str, Any] | None, bool]:
    """Return (where, matches_nothing); None alone represents match-all."""
    if isinstance(raw, dict) and len(raw) == 1:
        field, condition = next(iter(raw.items()))
        # These are native Chroma predicates outside the canonical vocabulary.
        if field in ('$and', '$or') or (
            isinstance(condition, dict) and set(condition) in ({'$contains'}, {'$not_contains'})
        ):
            return raw, False
    if isinstance(raw, dict) and any(condition == {} for condition in raw.values()):
        raise ValueError('Filter operator expression must not be empty')
    predicates = []
    for field, op, value in normalize_filter(raw):
        if isinstance(value, list) and not value:
            if op == '$in':
                return None, True
            if op == '$nin':
                continue
        condition = raw[field]
        predicates.append({field: {op: value} if isinstance(condition, dict) else condition})
    if len(predicates) > 1:
        return {'$and': predicates}, False
    return (predicates[0] if predicates else None), False


class ChromaVectorDatabase(VectorDatabase):
    def __init__(self, ap: app.Application, base_path: str = './data/chroma'):
        self.ap = ap
        self._base_path = os.fspath(base_path)
        self.client = PersistentClient(path=self._base_path)
        self._collections = {}
        self._runtime_cache_limit = runtime_cache_limit(ap)
        self._fts = SQLiteFTSIndex(os.path.join(self._base_path, _FTS_DB_FILENAME))
        self._fts_synced_collections: set[str] = set()

    async def close(self) -> None:
        # Chroma's PersistentClient has no public close API. Collection
        # wrappers are safe to discard and otherwise retain every collection
        # touched during the lifetime of this application object.
        self._collections.clear()
        self._fts_synced_collections.clear()
        await asyncio.to_thread(self._fts.close)

    @classmethod
    def supported_search_types(cls) -> list[SearchType]:
        return [SearchType.VECTOR, SearchType.FULL_TEXT, SearchType.HYBRID]

    async def get_or_create_collection(self, collection: str) -> chromadb.Collection:
        if collection not in self._collections:
            runtime_collection = await asyncio.to_thread(self.client.get_or_create_collection, name=collection)
            remember_bounded_mapping(
                self._collections,
                collection,
                runtime_collection,
                self._runtime_cache_limit,
            )
            self.ap.logger.info(f"Chroma collection '{collection}' accessed/created.")
        return self._collections[collection]

    async def _backfill_fts_collection(self, col: chromadb.Collection, collection: str) -> None:
        offset = 0
        while True:
            batch = await asyncio.to_thread(
                col.get,
                include=['metadatas', 'documents'],
                limit=_FTS_BACKFILL_BATCH,
                offset=offset,
            )
            batch_ids = batch.get('ids', []) or []
            if not batch_ids:
                break
            batch_docs = batch.get('documents', []) or [None] * len(batch_ids)
            batch_metas = batch.get('metadatas', []) or [None] * len(batch_ids)
            await asyncio.to_thread(self._fts.upsert_documents, collection, batch_ids, batch_docs, batch_metas)
            if len(batch_ids) < _FTS_BACKFILL_BATCH:
                break
            offset += len(batch_ids)
        await asyncio.to_thread(self._fts.mark_collection_synced, collection)
        self._fts_synced_collections.add(collection)

    async def _ensure_fts_collection(self, col: chromadb.Collection, collection: str) -> None:
        if not self._fts.available or collection in self._fts_synced_collections:
            return
        if await asyncio.to_thread(self._fts.is_collection_synced, collection):
            self._fts_synced_collections.add(collection)
            return
        col_count = await asyncio.to_thread(col.count)
        if col_count == 0:
            await asyncio.to_thread(self._fts.mark_collection_synced, collection)
            self._fts_synced_collections.add(collection)
            return
        await self._backfill_fts_collection(col, collection)

    async def add_embeddings(
        self,
        collection: str,
        ids: list[str],
        embeddings_list: list[list[float]],
        metadatas: list[dict[str, Any]],
        documents: list[str] | None = None,
    ) -> None:
        col = await self.get_or_create_collection(collection)
        kwargs: dict[str, Any] = dict(embeddings=embeddings_list, ids=ids, metadatas=metadatas)
        if documents is not None:
            kwargs['documents'] = documents
        await asyncio.to_thread(col.upsert, **kwargs)

        if self._fts.available and ids:
            if collection not in self._fts_synced_collections:
                if await asyncio.to_thread(self._fts.is_collection_synced, collection):
                    self._fts_synced_collections.add(collection)
                else:
                    col_count = await asyncio.to_thread(col.count)
                    if col_count > len(ids):
                        await self._backfill_fts_collection(col, collection)
                        self.ap.logger.info(f"Upserted {len(ids)} embeddings to Chroma collection '{collection}'.")
                        return
                    await asyncio.to_thread(self._fts.mark_collection_synced, collection)
                    self._fts_synced_collections.add(collection)
            fts_docs = documents if documents is not None else [None] * len(ids)
            await asyncio.to_thread(self._fts.upsert_documents, collection, ids, fts_docs, metadatas)

        self.ap.logger.info(f"Upserted {len(ids)} embeddings to Chroma collection '{collection}'.")

    async def search(
        self,
        collection: str,
        query_embedding: list[float],
        k: int = 5,
        search_type: str = 'vector',
        query_text: str = '',
        filter: dict[str, Any] | None = None,
        vector_weight: float | None = None,
    ) -> dict[str, Any]:
        where, matches_nothing = _build_chroma_where(filter)
        if matches_nothing:
            return {'ids': [[]], 'metadatas': [[]], 'distances': [[]], 'documents': [[]]}
        col = await self.get_or_create_collection(collection)

        if search_type == SearchType.FULL_TEXT:
            return await self._full_text_search(col, collection, k, query_text, where)
        elif search_type == SearchType.HYBRID:
            return await self._hybrid_search(
                col, collection, query_embedding, k, query_text, where, vector_weight=vector_weight
            )

        # Default: vector search
        return await self._vector_search(col, collection, query_embedding, k, where)

    async def _vector_search(
        self,
        col: chromadb.Collection,
        collection: str,
        query_embedding: list[float],
        k: int,
        filter: dict[str, Any] | None,
    ) -> dict[str, Any]:
        query_kwargs: dict[str, Any] = dict(
            query_embeddings=query_embedding,
            n_results=k,
            include=['metadatas', 'distances', 'documents'],
        )
        if filter:
            query_kwargs['where'] = filter
        results = await asyncio.to_thread(col.query, **query_kwargs)
        self.ap.logger.info(
            f"Chroma vector search in '{collection}' returned {len(results.get('ids', [[]])[0])} results."
        )
        return results

    async def _full_text_search(
        self,
        col: chromadb.Collection,
        collection: str,
        k: int,
        query_text: str,
        filter: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if not query_text or not query_text.strip() or k <= 0:
            return {'ids': [[]], 'metadatas': [[]], 'distances': [[]], 'documents': [[]]}

        if self._fts.available:
            fts_query = build_fts_query(query_text)
            if not fts_query:
                return {'ids': [[]], 'metadatas': [[]], 'distances': [[]], 'documents': [[]]}

            await self._ensure_fts_collection(col, collection)
            allowed_ids: list[str] | None = None
            if filter:
                filtered = await asyncio.to_thread(col.get, where=filter, include=[])
                allowed_ids = filtered.get('ids', []) or []
                if not allowed_ids:
                    return {'ids': [[]], 'metadatas': [[]], 'distances': [[]], 'documents': [[]]}

            scored = await asyncio.to_thread(
                self._fts.search,
                collection,
                fts_query,
                k,
                allowed_ids,
            )
            if not scored:
                return {'ids': [[]], 'metadatas': [[]], 'distances': [[]], 'documents': [[]]}

            top_ids = [doc_id for doc_id, _ in scored]
            fetched = await asyncio.to_thread(col.get, ids=top_ids, include=['metadatas', 'documents'])
            fetched_ids = fetched.get('ids', []) or []
            fetched_metas = fetched.get('metadatas', []) or [None] * len(fetched_ids)
            fetched_docs = fetched.get('documents', []) or [None] * len(fetched_ids)
            fetched_map: dict[str, tuple[Any, str | None]] = {
                fid: (fetched_metas[i], fetched_docs[i]) for i, fid in enumerate(fetched_ids)
            }

            present = [(doc_id, score) for doc_id, score in scored if doc_id in fetched_map]
            if not present:
                return {'ids': [[]], 'metadatas': [[]], 'distances': [[]], 'documents': [[]]}

            max_score = present[0][1]
            min_score = present[-1][1]
            score_range = max_score - min_score

            ids: list[str] = []
            metadatas: list[Any] = []
            documents: list[str | None] = []
            distances: list[float] = []
            for doc_id, score in present:
                meta, doc = fetched_map[doc_id]
                ids.append(doc_id)
                metadatas.append(meta)
                documents.append(doc)
                if score_range > 0.0:
                    distances.append(1.0 - (score - min_score) / score_range)
                else:
                    distances.append(0.0)

            self.ap.logger.info(f"Chroma FTS5 full-text search in '{collection}' returned {len(ids)} results.")
            return {'ids': [ids], 'metadatas': [metadatas], 'distances': [distances], 'documents': [documents]}

        # Fallback when SQLite FTS5 is unavailable at runtime
        fallback_kwargs: dict[str, Any] = dict(
            where_document={'$contains': query_text},
            include=['metadatas', 'documents'],
            limit=k,
        )
        if filter:
            fallback_kwargs['where'] = filter
        results = await asyncio.to_thread(col.get, **fallback_kwargs)
        raw_ids = results.get('ids', []) or []
        raw_metas = results.get('metadatas', []) or [None] * len(raw_ids)
        raw_docs = results.get('documents', []) or [None] * len(raw_ids)
        ids = raw_ids[:k]
        metadatas = raw_metas[: len(ids)]
        documents = raw_docs[: len(ids)]
        distances = [0.0] * len(ids)
        self.ap.logger.info(f"Chroma fallback full-text search in '{collection}' returned {len(ids)} results.")
        return {'ids': [ids], 'metadatas': [metadatas], 'distances': [distances], 'documents': [documents]}

    async def _hybrid_search(
        self,
        col: chromadb.Collection,
        collection: str,
        query_embedding: list[float],
        k: int,
        query_text: str,
        filter: dict[str, Any] | None,
        vector_weight: float | None = None,
    ) -> dict[str, Any]:
        # Fall back to pure vector search when no text is provided
        if not query_text:
            return await self._vector_search(col, collection, query_embedding, k, filter)
        if k <= 0:
            return {'ids': [[]], 'metadatas': [[]], 'distances': [[]], 'documents': [[]]}

        col_count = await asyncio.to_thread(col.count)
        if col_count == 0:
            return {'ids': [[]], 'metadatas': [[]], 'distances': [[]], 'documents': [[]]}

        # Over-fetch candidates in parallel so items ranked just outside top-k
        # in one channel can still be promoted by RRF fusion.
        vector_candidate_k = min(max(k * 3, 20), col_count)
        text_candidate_k = max(k * 3, 20)
        vector_task = self._vector_search(col, collection, query_embedding, vector_candidate_k, filter)
        text_task = self._full_text_search(col, collection, text_candidate_k, query_text, filter)
        vector_results, text_results = await asyncio.gather(vector_task, text_task)

        vector_ids = vector_results.get('ids', [[]])[0]
        text_ids = text_results.get('ids', [[]])[0]

        if not vector_ids and not text_ids:
            return {'ids': [[]], 'metadatas': [[]], 'distances': [[]], 'documents': [[]]}

        # RRF fusion
        weights = None
        if vector_weight is not None:
            weights = [vector_weight, 1.0 - vector_weight]
        self.ap.logger.info(
            f"Chroma hybrid fusion config in '{collection}': "
            f'vector_weight={vector_weight}, weights={weights or [1.0, 1.0]}, '
            f'vector_hits={len(vector_ids)}, text_hits={len(text_ids)}'
        )
        fused = self._rrf_fuse([vector_ids, text_ids], k, weights=weights)
        if not fused:
            return {'ids': [[]], 'metadatas': [[]], 'distances': [[]], 'documents': [[]]}

        fused_ids = [doc_id for doc_id, _ in fused]

        # Fetch full metadata and documents for fused results
        fetched = await asyncio.to_thread(col.get, ids=fused_ids, include=['metadatas', 'documents'])

        # col.get returns results in arbitrary order; re-order to match fused ranking
        fetched_map: dict[str, tuple] = {}
        for i, fid in enumerate(fetched.get('ids', [])):
            meta = (fetched.get('metadatas') or [None] * len(fetched['ids']))[i]
            doc = (fetched.get('documents') or [None] * len(fetched['ids']))[i]
            fetched_map[fid] = (meta, doc)

        ordered_ids = []
        ordered_metas = []
        ordered_docs = []
        ordered_dists = []

        # Normalize RRF scores to 0~1 distances via min-max scaling.
        # Raw RRF scores are tiny (e.g. 0.016~0.033 with k=60) so a naive
        # ``1 - score`` would compress all distances into a narrow 0.96~0.98
        # band with almost no discriminative power.  Min-max normalization
        # spreads them across the full 0~1 range (0.0 = best match).
        max_score = fused[0][1]
        min_score = fused[-1][1]
        score_range = max_score - min_score

        for doc_id, score in fused:
            if doc_id in fetched_map:
                meta, doc = fetched_map[doc_id]
                ordered_ids.append(doc_id)
                ordered_metas.append(meta)
                ordered_docs.append(doc)
                if score_range > 0:
                    ordered_dists.append(1.0 - (score - min_score) / score_range)
                else:
                    ordered_dists.append(0.0)

        self.ap.logger.info(
            f"Chroma hybrid search in '{collection}' returned {len(ordered_ids)} results "
            f'(vector={len(vector_ids)}, text={len(text_ids)}).'
        )
        return {
            'ids': [ordered_ids],
            'metadatas': [ordered_metas],
            'distances': [ordered_dists],
            'documents': [ordered_docs],
        }

    @staticmethod
    def _rrf_fuse(result_lists: list[list[str]], k: int, weights: list[float] | None = None) -> list[tuple[str, float]]:
        """Reciprocal Rank Fusion over multiple ranked ID lists.

        Returns a list of (doc_id, rrf_score) sorted by descending score,
        truncated to *k* entries.

        Args:
            result_lists: Ranked ID lists from different search methods.
            k: Number of results to return.
            weights: Per-list weights.  ``None`` means equal weight (1.0 each).
        """
        if weights is None:
            weights = [1.0] * len(result_lists)
        scores: dict[str, float] = {}
        for list_idx, ranked_ids in enumerate(result_lists):
            w = weights[list_idx]
            for rank, doc_id in enumerate(ranked_ids):
                scores[doc_id] = scores.get(doc_id, 0.0) + w / (_RRF_K + rank + 1)
        sorted_results = sorted(scores.items(), key=lambda x: x[1], reverse=True)
        return sorted_results[:k]

    async def delete_by_file_id(self, collection: str, file_id: str) -> None:
        col = await self.get_or_create_collection(collection)
        await asyncio.to_thread(col.delete, where={'file_id': file_id})
        if self._fts.available:
            await asyncio.to_thread(self._fts.delete_by_file_id, collection, file_id)
        self.ap.logger.info(f"Deleted embeddings from Chroma collection '{collection}' with file_id: {file_id}")

    async def delete_by_filter(self, collection: str, filter: dict[str, Any]) -> int:
        where, matches_nothing = _build_chroma_where(filter)
        if matches_nothing:
            return 0
        col = await self.get_or_create_collection(collection)
        if where is None:
            # Chroma requires a selector for delete. Keep the collection and
            # remove its records in client-supported batches.
            ids = (await asyncio.to_thread(col.get, include=[]))['ids']
            if not ids:
                return 0
            batch_size = await asyncio.to_thread(self.client.get_max_batch_size)
            for start in range(0, len(ids), batch_size):
                batch = ids[start : start + batch_size]
                await asyncio.to_thread(col.delete, ids=batch)
                if self._fts.available:
                    await asyncio.to_thread(self._fts.delete_by_ids, collection, batch)
            return len(ids)

        matching_ids: list[str] = []
        if self._fts.available:
            matching = await asyncio.to_thread(col.get, where=where, include=[])
            matching_ids = matching.get('ids', []) or []
        await asyncio.to_thread(col.delete, where=where)
        if self._fts.available and matching_ids:
            await asyncio.to_thread(self._fts.delete_by_ids, collection, matching_ids)
        self.ap.logger.info(f"Deleted embeddings from Chroma collection '{collection}' by filter")
        return 0  # Chroma delete does not return a count

    async def list_by_filter(
        self,
        collection: str,
        filter: dict[str, Any] | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        where, matches_nothing = _build_chroma_where(filter)
        if matches_nothing:
            return [], 0
        col = await self.get_or_create_collection(collection)
        get_kwargs: dict[str, Any] = dict(
            include=['metadatas', 'documents'],
            limit=limit,
            offset=offset,
        )
        if where is not None:
            get_kwargs['where'] = where
        results = await asyncio.to_thread(col.get, **get_kwargs)

        ids = results.get('ids', [])
        metadatas = results.get('metadatas', []) or [None] * len(ids)
        documents = results.get('documents', []) or [None] * len(ids)

        items = []
        for i, vid in enumerate(ids):
            items.append(
                {
                    'id': vid,
                    'document': documents[i] if i < len(documents) else None,
                    'metadata': metadatas[i] if i < len(metadatas) else {},
                }
            )

        # Chroma col.count() gives total in collection; filtered count not available
        total = await asyncio.to_thread(col.count) if where is None else -1
        return items, total

    async def delete_collection(self, collection: str):
        if collection in self._collections:
            del self._collections[collection]
        self._fts_synced_collections.discard(collection)
        if self._fts.available:
            await asyncio.to_thread(self._fts.delete_collection, collection)

        try:
            await asyncio.to_thread(self.client.delete_collection, name=collection)
        except chromadb.errors.NotFoundError:
            self.ap.logger.warning(f"Chroma collection '{collection}' not found.")
            return
        self.ap.logger.info(f"Chroma collection '{collection}' deleted.")
