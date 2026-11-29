from __future__ import annotations
import asyncio
import math
import re
from typing import Any
from chromadb import PersistentClient
from langbot.pkg.vector.vdb import (
    VectorDatabase,
    SearchType,
    remember_bounded_mapping,
    runtime_cache_limit,
)
from langbot.pkg.core import app
import chromadb
import chromadb.errors

# RRF smoothing constant (standard value from the literature)
_RRF_K = 60
_BM25_K1 = 1.2
_BM25_B = 0.75
_EXACT_PHRASE_BONUS = 1.5
_LEXICAL_STOP_WORDS = frozenset(
    {
        'the',
        'and',
        'for',
        'with',
        'did',
        'does',
        'was',
        'were',
        'are',
        'is',
        'what',
        'when',
        'where',
        'who',
        'how',
        'why',
        'has',
        'have',
        'had',
        'can',
        'could',
        'would',
        'should',
        'will',
        'about',
        'from',
        'that',
        'this',
        'into',
        'over',
        'her',
        'his',
        'she',
        'he',
        'they',
        'them',
        'their',
        'you',
        'your',
        'our',
        'not',
        'but',
        'all',
        'any',
        'been',
        'being',
        'more',
        'most',
        'some',
        'such',
        'than',
        'too',
        'very',
        'in',
        'on',
        'at',
        'to',
        'of',
        'by',
        'as',
        'or',
        'an',
        'it',
        'be',
        'do',
        'a',
    }
)
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9_'-]+")
_CJK_RUN_RE = re.compile(r'[\u4e00-\u9fff]+')


def _normalize_ascii_token(raw: str) -> str:
    token = raw.strip("'-_").casefold()
    if token.endswith("'s") and len(token) > 2:
        token = token[:-2]
    return token


def _extract_lexical_terms(query_text: str, max_terms: int = 12) -> list[str]:
    """Extract normalized ASCII and CJK lexical terms, capped for safe $regex prefiltering."""
    seen: dict[str, tuple[int, int, int]] = {}
    order = 0

    def _record(term: str, priority: int) -> None:
        nonlocal order
        if not term:
            return
        if term not in seen:
            seen[term] = (priority, len(term), -order)
            order += 1

    for raw in _ASCII_TOKEN_RE.findall(query_text or ''):
        token = _normalize_ascii_token(raw)
        if len(token) < 2 or token in _LEXICAL_STOP_WORDS:
            continue
        is_distinctive = int(any(ch.isdigit() or ch in '-_' for ch in token) or len(token) >= 6)
        _record(token, is_distinctive)

    for run in _CJK_RUN_RE.findall(query_text or ''):
        if len(run) == 1:
            _record(run, 0)
            continue
        if 2 < len(run) <= 6:
            _record(run, 1)
        for pos in range(len(run) - 1):
            _record(run[pos : pos + 2], 0)

    if not seen:
        stripped = (query_text or '').strip()
        return [stripped] if stripped else []

    ranked = sorted(seen.items(), key=lambda item: item[1], reverse=True)
    return [term for term, _ in ranked[:max_terms]]


def _bm25_rank_documents(
    query_text: str,
    terms: list[str],
    ids: list[str],
    documents: list[str | None],
    metadatas: list[Any],
    k: int,
) -> tuple[list[str], list[Any], list[str | None], list[float]]:
    """Score candidate documents with Okapi BM25 and return top-k sorted by 0..1 distances."""
    n_docs = len(ids)
    if n_docs == 0 or k <= 0 or not terms:
        return [], [], [], []

    normalized_query = ' '.join((query_text or '').casefold().split())
    doc_lower_list: list[str] = []
    doc_term_counts: list[dict[str, int]] = []
    doc_lengths: list[int] = []
    df_counts: dict[str, int] = {term: 0 for term in terms}

    for doc in documents:
        doc_lower = (doc or '').casefold()
        doc_lower_list.append(doc_lower)
        ascii_counts: dict[str, int] = {}
        for raw in _ASCII_TOKEN_RE.findall(doc_lower):
            token = _normalize_ascii_token(raw)
            if token:
                ascii_counts[token] = ascii_counts.get(token, 0) + 1
        cjk_chars = sum(len(run) for run in _CJK_RUN_RE.findall(doc_lower))
        doc_lengths.append(max(sum(ascii_counts.values()) + cjk_chars, 1))

        counts: dict[str, int] = {}
        for term in terms:
            if term.isascii():
                tf = ascii_counts.get(term, 0)
            else:
                tf = doc_lower.count(term)
            if tf > 0:
                counts[term] = tf
                df_counts[term] += 1
        doc_term_counts.append(counts)

    avgdl = sum(doc_lengths) / n_docs if n_docs else 1.0
    scored: list[tuple[float, int]] = []
    for idx in range(n_docs):
        counts = doc_term_counts[idx]
        dl = doc_lengths[idx]
        score = 0.0
        for term in terms:
            tf = counts.get(term, 0)
            if tf <= 0:
                continue
            df = df_counts[term]
            idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
            norm_tf = (tf * (_BM25_K1 + 1.0)) / (tf + _BM25_K1 * (1.0 - _BM25_B + _BM25_B * (dl / avgdl)))
            score += idf * norm_tf
        if len(normalized_query) >= 2 and normalized_query in ' '.join(doc_lower_list[idx].split()):
            score += _EXACT_PHRASE_BONUS
        if score > 0.0:
            scored.append((score, idx))

    if not scored:
        return [], [], [], []

    scored.sort(key=lambda item: (-item[0], item[1]))
    top = scored[:k]
    max_score = top[0][0]
    min_score = top[-1][0]
    score_range = max_score - min_score

    out_ids: list[str] = []
    out_metas: list[Any] = []
    out_docs: list[str | None] = []
    out_dists: list[float] = []
    for score, idx in top:
        out_ids.append(ids[idx])
        out_metas.append(metadatas[idx] if idx < len(metadatas) else None)
        out_docs.append(documents[idx] if idx < len(documents) else None)
        if score_range > 0.0:
            out_dists.append(1.0 - (score - min_score) / score_range)
        else:
            out_dists.append(0.0)
    return out_ids, out_metas, out_docs, out_dists


class ChromaVectorDatabase(VectorDatabase):
    def __init__(self, ap: app.Application, base_path: str = './data/chroma'):
        self.ap = ap
        self.client = PersistentClient(path=base_path)
        self._collections = {}
        self._runtime_cache_limit = runtime_cache_limit(ap)

    async def close(self) -> None:
        # Chroma's PersistentClient has no public close API. Collection
        # wrappers are safe to discard and otherwise retain every collection
        # touched during the lifetime of this application object.
        self._collections.clear()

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
        col = await self.get_or_create_collection(collection)

        if search_type == SearchType.FULL_TEXT:
            return await self._full_text_search(col, collection, k, query_text, filter)
        elif search_type == SearchType.HYBRID:
            return await self._hybrid_search(
                col, collection, query_embedding, k, query_text, filter, vector_weight=vector_weight
            )

        # Default: vector search
        return await self._vector_search(col, collection, query_embedding, k, filter)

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

        terms = _extract_lexical_terms(query_text)
        if not terms:
            return {'ids': [[]], 'metadatas': [[]], 'distances': [[]], 'documents': [[]]}

        # Chroma 1.5.x native Search() / SparseVectorIndexConfig is Chroma Cloud
        # only (NotImplementedError on local PersistentClient). Local full-text
        # therefore uses case-insensitive tokenized $regex prefiltering paired
        # with in-process Okapi BM25 ranking.
        pattern = '(?i)(?:' + '|'.join(re.escape(term) for term in terms) + ')'
        candidate_limit = min(max(k * 50, 500), 2000)
        get_kwargs: dict[str, Any] = dict(
            where_document={'$regex': pattern},
            include=['metadatas', 'documents'],
            limit=candidate_limit,
        )
        if filter:
            get_kwargs['where'] = filter

        used_regex = True
        try:
            results = await asyncio.to_thread(col.get, **get_kwargs)
        except Exception:
            used_regex = False
            fallback_kwargs: dict[str, Any] = dict(
                where_document={'$contains': query_text},
                include=['metadatas', 'documents'],
                limit=k,
            )
            if filter:
                fallback_kwargs['where'] = filter
            results = await asyncio.to_thread(col.get, **fallback_kwargs)

        raw_ids = results.get('ids', [])
        raw_metas = results.get('metadatas', []) or [None] * len(raw_ids)
        raw_docs = results.get('documents', []) or [None] * len(raw_ids)
        if not raw_ids:
            return {'ids': [[]], 'metadatas': [[]], 'distances': [[]], 'documents': [[]]}

        if used_regex:
            ids, metadatas, documents, distances = _bm25_rank_documents(
                query_text,
                terms,
                raw_ids,
                raw_docs,
                raw_metas,
                k,
            )
        else:
            ids = raw_ids[:k]
            metadatas = raw_metas[: len(ids)]
            documents = raw_docs[: len(ids)]
            distances = [0.0] * len(ids)

        self.ap.logger.info(f"Chroma full-text search in '{collection}' returned {len(ids)} results.")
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
        self.ap.logger.info(f"Deleted embeddings from Chroma collection '{collection}' with file_id: {file_id}")

    async def delete_by_filter(self, collection: str, filter: dict[str, Any]) -> int:
        col = await self.get_or_create_collection(collection)
        await asyncio.to_thread(col.delete, where=filter)
        self.ap.logger.info(f"Deleted embeddings from Chroma collection '{collection}' by filter")
        return 0  # Chroma delete does not return a count

    async def list_by_filter(
        self,
        collection: str,
        filter: dict[str, Any] | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        col = await self.get_or_create_collection(collection)
        get_kwargs: dict[str, Any] = dict(
            include=['metadatas', 'documents'],
            limit=limit,
            offset=offset,
        )
        if filter:
            get_kwargs['where'] = filter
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
        total = await asyncio.to_thread(col.count) if not filter else -1
        return items, total

    async def delete_collection(self, collection: str):
        if collection in self._collections:
            del self._collections[collection]

        try:
            await asyncio.to_thread(self.client.delete_collection, name=collection)
        except chromadb.errors.NotFoundError:
            self.ap.logger.warning(f"Chroma collection '{collection}' not found.")
            return
        self.ap.logger.info(f"Chroma collection '{collection}' deleted.")
