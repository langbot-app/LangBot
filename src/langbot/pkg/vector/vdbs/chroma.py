from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import threading
from typing import Any

import chromadb
import chromadb.errors
from chromadb import PersistentClient

from langbot.pkg.core import app
from langbot.pkg.vector.vdb import (
    SearchType,
    VectorDatabase,
    remember_bounded_mapping,
    runtime_cache_limit,
)

# RRF smoothing constant (standard value from the literature)
_RRF_K = 60
_FTS_DB_FILENAME = 'fulltext_fts5.sqlite3'
_FTS_BACKFILL_BATCH = 1000
_FTS_SQL_IN_LIMIT = 500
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


def _cjk_tokens(text: str, include_unigrams: bool = True) -> list[str]:
    tokens: list[str] = []
    for run in _CJK_RUN_RE.findall(text or ''):
        if len(run) == 1:
            tokens.append(run)
            continue
        if include_unigrams:
            tokens.extend(run)
        for pos in range(len(run) - 1):
            tokens.append(run[pos : pos + 2])
    return tokens


def _prepare_fts_text(text: str | None) -> str:
    """Prepare document text for SQLite FTS5 indexing (English Porter + CJK bigrams)."""
    raw = text or ''
    cjk = _cjk_tokens(raw, include_unigrams=True)
    if not cjk:
        return raw
    return f'{raw}\n{" ".join(cjk)}'


def _build_fts_query(query_text: str, max_terms: int = 32) -> str:
    """Build a safe SQLite FTS5 OR-match expression from raw user query text."""
    seen: dict[str, tuple[int, int, int]] = {}
    order = 0

    def _record(term: str, priority: int) -> None:
        nonlocal order
        cleaned = term.replace('"', '').strip()
        if not cleaned or not any(ch.isalnum() for ch in cleaned):
            return
        if cleaned not in seen:
            seen[cleaned] = (priority, len(cleaned), -order)
            order += 1

    raw_ascii: list[str] = []
    for raw in _ASCII_TOKEN_RE.findall(query_text or ''):
        token = _normalize_ascii_token(raw)
        if not token or not any(ch.isalnum() for ch in token):
            continue
        raw_ascii.append(token)
        if token in _LEXICAL_STOP_WORDS:
            continue
        if len(token) < 2 and not token.isdigit():
            continue
        is_distinctive = int(any(ch.isdigit() or ch in '-_' for ch in token) or len(token) >= 6)
        _record(token, is_distinctive)

    for run in _CJK_RUN_RE.findall(query_text or ''):
        if len(run) == 1:
            _record(run, 0)
            continue
        for pos in range(len(run) - 1):
            _record(run[pos : pos + 2], 1)

    if not seen:
        for token in raw_ascii:
            _record(token, 0)

    if not seen:
        return ''

    ranked = sorted(seen.items(), key=lambda item: item[1], reverse=True)
    return ' OR '.join(f'"{term}"' for term, _ in ranked[:max_terms])


class _ChromaFTSIndex:
    """Companion SQLite FTS5 + BM25 index for local Chroma PersistentClient.

    Local Chroma 1.5.x does not support native BM25/Search APIs (Cloud only),
    and ``col.get(where_document={'$regex': ...}, limit=...)`` truncates in
    SQLite insertion order on large corpora. Maintaining a companion FTS5 table
    next to Chroma provides global BM25 ranking with millisecond latency and
    zero external dependencies.
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self.available = False
        self._open()

    def _open(self) -> None:
        os.makedirs(os.path.dirname(self._db_path) or '.', exist_ok=True)
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=NORMAL')
            conn.execute('PRAGMA busy_timeout=5000')
            conn.execute('PRAGMA temp_store=MEMORY')
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS fts_collections (
                        collection TEXT PRIMARY KEY
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS fts_entries (
                        rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                        collection TEXT NOT NULL,
                        doc_id TEXT NOT NULL,
                        file_id TEXT NOT NULL DEFAULT '',
                        UNIQUE (collection, doc_id)
                    )
                    """
                )
                conn.execute('CREATE INDEX IF NOT EXISTS idx_fts_entries_file ON fts_entries(collection, file_id)')
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS fts_docs USING fts5(
                        content,
                        tokenize = 'porter unicode61 remove_diacritics 2'
                    )
                    """
                )
        except sqlite3.Error:
            conn.close()
            self._conn = None
            self.available = False
            return
        self._conn = conn
        self.available = True

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None
                    self.available = False

    def is_collection_synced(self, collection: str) -> bool:
        with self._lock:
            if not self.available or self._conn is None:
                return False
            row = self._conn.execute(
                'SELECT 1 FROM fts_collections WHERE collection = ?',
                (collection,),
            ).fetchone()
            return row is not None

    def mark_collection_synced(self, collection: str) -> None:
        with self._lock:
            if not self.available or self._conn is None:
                return
            with self._conn:
                self._conn.execute(
                    'INSERT OR IGNORE INTO fts_collections(collection) VALUES (?)',
                    (collection,),
                )

    def upsert_documents(
        self,
        collection: str,
        ids: list[str],
        documents: list[str | None],
        metadatas: list[dict[str, Any] | None],
    ) -> None:
        if not ids:
            return
        with self._lock:
            if not self.available or self._conn is None:
                return
            with self._conn:
                for idx, doc_id in enumerate(ids):
                    doc_text = documents[idx] if idx < len(documents) else None
                    meta = metadatas[idx] if idx < len(metadatas) else None
                    raw_file_id = meta.get('file_id') if isinstance(meta, dict) else None
                    file_id = str(raw_file_id) if raw_file_id is not None else ''
                    indexed_text = _prepare_fts_text(doc_text)

                    existing = self._conn.execute(
                        'SELECT rowid FROM fts_entries WHERE collection = ? AND doc_id = ?',
                        (collection, doc_id),
                    ).fetchone()
                    if existing is not None:
                        rid = existing[0]
                        self._conn.execute('DELETE FROM fts_docs WHERE rowid = ?', (rid,))
                        self._conn.execute(
                            'UPDATE fts_entries SET file_id = ? WHERE rowid = ?',
                            (file_id, rid),
                        )
                    else:
                        cur = self._conn.execute(
                            'INSERT INTO fts_entries(collection, doc_id, file_id) VALUES (?, ?, ?)',
                            (collection, doc_id, file_id),
                        )
                        rid = cur.lastrowid
                    self._conn.execute(
                        'INSERT INTO fts_docs(rowid, content) VALUES (?, ?)',
                        (rid, indexed_text),
                    )

    def delete_by_file_id(self, collection: str, file_id: str) -> None:
        with self._lock:
            if not self.available or self._conn is None:
                return
            with self._conn:
                rows = self._conn.execute(
                    'SELECT rowid FROM fts_entries WHERE collection = ? AND file_id = ?',
                    (collection, file_id),
                ).fetchall()
                if not rows:
                    return
                rids = [(row[0],) for row in rows]
                self._conn.executemany('DELETE FROM fts_docs WHERE rowid = ?', rids)
                self._conn.executemany('DELETE FROM fts_entries WHERE rowid = ?', rids)

    def delete_by_ids(self, collection: str, ids: list[str]) -> None:
        if not ids:
            return
        with self._lock:
            if not self.available or self._conn is None:
                return
            with self._conn:
                for start in range(0, len(ids), _FTS_SQL_IN_LIMIT):
                    batch = ids[start : start + _FTS_SQL_IN_LIMIT]
                    placeholders = ','.join('?' for _ in batch)
                    rows = self._conn.execute(
                        f'SELECT rowid FROM fts_entries WHERE collection = ? AND doc_id IN ({placeholders})',
                        [collection, *batch],
                    ).fetchall()
                    if not rows:
                        continue
                    rids = [(row[0],) for row in rows]
                    self._conn.executemany('DELETE FROM fts_docs WHERE rowid = ?', rids)
                    self._conn.executemany('DELETE FROM fts_entries WHERE rowid = ?', rids)

    def delete_collection(self, collection: str) -> None:
        with self._lock:
            if not self.available or self._conn is None:
                return
            with self._conn:
                self._conn.execute(
                    'DELETE FROM fts_docs WHERE rowid IN (SELECT rowid FROM fts_entries WHERE collection = ?)',
                    (collection,),
                )
                self._conn.execute('DELETE FROM fts_entries WHERE collection = ?', (collection,))
                self._conn.execute('DELETE FROM fts_collections WHERE collection = ?', (collection,))

    def search(
        self,
        collection: str,
        fts_query: str,
        limit: int,
        allowed_ids: list[str] | None = None,
    ) -> list[tuple[str, float]]:
        if not fts_query or limit <= 0:
            return []
        with self._lock:
            if not self.available or self._conn is None:
                return []
            if allowed_ids is not None:
                if not allowed_ids:
                    return []
                if len(allowed_ids) <= _FTS_SQL_IN_LIMIT:
                    placeholders = ','.join('?' for _ in allowed_ids)
                    rows = self._conn.execute(
                        f"""
                        SELECT e.doc_id, bm25(fts_docs) AS score
                        FROM fts_docs
                        JOIN fts_entries e ON e.rowid = fts_docs.rowid
                        WHERE fts_docs MATCH ? AND e.collection = ? AND e.doc_id IN ({placeholders})
                        ORDER BY score ASC
                        LIMIT ?
                        """,
                        [fts_query, collection, *allowed_ids, limit],
                    ).fetchall()
                    return [(doc_id, -float(score)) for doc_id, score in rows]
                allowed_set = set(allowed_ids)
                overfetch = max(limit * 20, 500)
                rows = self._conn.execute(
                    """
                    SELECT e.doc_id, bm25(fts_docs) AS score
                    FROM fts_docs
                    JOIN fts_entries e ON e.rowid = fts_docs.rowid
                    WHERE fts_docs MATCH ? AND e.collection = ?
                    ORDER BY score ASC
                    LIMIT ?
                    """,
                    (fts_query, collection, overfetch),
                ).fetchall()
                filtered = [(doc_id, -float(score)) for doc_id, score in rows if doc_id in allowed_set]
                return filtered[:limit]

            rows = self._conn.execute(
                """
                SELECT e.doc_id, bm25(fts_docs) AS score
                FROM fts_docs
                JOIN fts_entries e ON e.rowid = fts_docs.rowid
                WHERE fts_docs MATCH ? AND e.collection = ?
                ORDER BY score ASC
                LIMIT ?
                """,
                (fts_query, collection, limit),
            ).fetchall()
            return [(doc_id, -float(score)) for doc_id, score in rows]


class ChromaVectorDatabase(VectorDatabase):
    def __init__(self, ap: app.Application, base_path: str = './data/chroma'):
        self.ap = ap
        self._base_path = os.fspath(base_path)
        self.client = PersistentClient(path=self._base_path)
        self._collections = {}
        self._runtime_cache_limit = runtime_cache_limit(ap)
        self._fts = _ChromaFTSIndex(os.path.join(self._base_path, _FTS_DB_FILENAME))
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

        if self._fts.available:
            fts_query = _build_fts_query(query_text)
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
        col = await self.get_or_create_collection(collection)
        matching_ids: list[str] = []
        if self._fts.available:
            matching = await asyncio.to_thread(col.get, where=filter, include=[])
            matching_ids = matching.get('ids', []) or []
        await asyncio.to_thread(col.delete, where=filter)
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
        self._fts_synced_collections.discard(collection)
        if self._fts.available:
            await asyncio.to_thread(self._fts.delete_collection, collection)

        try:
            await asyncio.to_thread(self.client.delete_collection, name=collection)
        except chromadb.errors.NotFoundError:
            self.ap.logger.warning(f"Chroma collection '{collection}' not found.")
            return
        self.ap.logger.info(f"Chroma collection '{collection}' deleted.")
