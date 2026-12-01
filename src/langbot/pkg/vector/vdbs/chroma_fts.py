"""SQLite FTS5 + BM25 helper owned by the persistence layer."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from typing import Any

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


def prepare_fts_text(text: str | None) -> str:
    """Prepare document text for SQLite FTS5 indexing (English Porter + CJK bigrams)."""
    raw = text or ''
    cjk = _cjk_tokens(raw, include_unigrams=True)
    if not cjk:
        return raw
    return f'{raw}\n{" ".join(cjk)}'


def build_fts_query(query_text: str, max_terms: int = 32) -> str:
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


class SQLiteFTSIndex:
    """Companion SQLite FTS5 + BM25 index for local vector stores without native BM25."""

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
                    indexed_text = prepare_fts_text(doc_text)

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
