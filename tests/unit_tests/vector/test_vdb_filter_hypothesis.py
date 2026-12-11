"""Issue #3438 Phase 1: exact metadata truth versus executable local backends.

Missing fields satisfy negative predicates ($ne/$nin), but no positive predicate.
SQL NULL represents an absent metadata field. Fixed-schema builders deliberately
strip unsupported fields; their scope predicates must be supplied separately.
Milvus/Valkey checks validate emitted syntax/data preservation, not server execution.
"""

from __future__ import annotations

import asyncio
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import unquote
from uuid import UUID

import chromadb
import pytest
from chromadb.config import Settings
from hypothesis import example, given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
from qdrant_client import AsyncQdrantClient
from sqlalchemy import create_engine, delete, select, text

from langbot.pkg.vector.vdbs.chroma import ChromaVectorDatabase
from langbot.pkg.vector.vdbs.chroma_fts import SQLiteFTSIndex
from langbot.pkg.vector.vdbs.milvus import _build_milvus_expr
from langbot.pkg.vector.vdbs.pgvector_db import (
    PgVectorDatabase,
    PgVectorEntry,
    PgVectorScope,
    _build_pg_conditions,
)
from langbot.pkg.vector.vdbs.qdrant import QdrantVectorDatabase, _build_qdrant_filter
from langbot.pkg.vector.vdbs.valkey_search import ValkeySearchVectorDatabase

FAST = scaled_settings(max_examples=20, deadline=None, derandomize=True)
BUILDERS = scaled_settings(max_examples=40, deadline=None, derandomize=True)
# Include punctuation deliberately, as unrestricted text rarely hits every delimiter.
STRINGS = st.text(
    alphabet=st.one_of(st.characters(categories=('L', 'N', 'So')), st.sampled_from(list(' "\'\\[]{}*%|@:;(),.-_!'))),
    max_size=12,
)
OPS = ('$eq', '$ne', '$gt', '$gte', '$lt', '$lte', '$in', '$nin')
MISSING = object()


def run_async(coro):
    """Keep timers pending: restricted Linux sockets can lose thread wakeups."""

    async def run():
        async def tick():
            while True:
                await asyncio.sleep(0.001)

        timer = asyncio.create_task(tick())
        try:
            return await coro
        finally:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)

    with ThreadPoolExecutor() as executor:
        loop = asyncio.new_event_loop()
        loop.set_default_executor(executor)
        try:
            return loop.run_until_complete(run())
        finally:
            loop.close()


def matches(metadata, raw):
    """Independent canonical Oracle: no production normalizer or builder calls."""
    for field, condition in (raw or {}).items():
        actual = metadata.get(field, MISSING)
        for op, wanted in (condition if isinstance(condition, dict) else {'$eq': condition}).items():
            if op == '$eq':
                ok = actual is not MISSING and actual == wanted
            elif op == '$ne':
                ok = actual is MISSING or actual != wanted
            elif op == '$in':
                ok = actual is not MISSING and actual in wanted
            elif op == '$nin':
                ok = actual is MISSING or actual not in wanted
            elif actual is MISSING:
                ok = False
            elif op == '$gt':
                ok = actual > wanted
            elif op == '$gte':
                ok = actual >= wanted
            elif op == '$lt':
                ok = actual < wanted
            elif op == '$lte':
                ok = actual <= wanted
            else:
                raise AssertionError(f'Unknown Oracle operator {op}')
            if not ok:
                return False
    return True


@st.composite
def filters(draw, *, sql=False):
    if draw(st.integers(0, 9)) == 0:
        return draw(st.sampled_from([None, {}]))
    fields = ['file_id', 'text', 'uuid'] if sql else ['file_id', 'workspace_id', 'score']
    keys = draw(st.lists(st.sampled_from(fields), min_size=1, max_size=3, unique=True))
    result = {}
    for key in keys:
        values = st.integers(-3, 3) if key == 'score' else STRINGS
        ops = OPS if key == 'score' or sql else ('$eq', '$ne', '$in', '$nin')
        op = draw(st.sampled_from(ops))
        value = draw(st.lists(values, max_size=3)) if op in ('$in', '$nin') else draw(values)
        result[key] = value if op == '$eq' and draw(st.booleans()) else {op: value}
    return result


RECORDS = st.lists(
    st.fixed_dictionaries({'workspace_id': STRINGS, 'file_id': STRINGS}, optional={'score': st.integers(-3, 3)}),
    min_size=1,
    max_size=6,
)


@pytest.fixture(scope='module', params=['chroma', 'qdrant'])
def backend(request, tmp_path_factory):
    """Use real adapters, replacing only network/persistence client construction."""
    ap = SimpleNamespace(logger=logging.getLogger(__name__))
    if request.param == 'chroma':
        db = ChromaVectorDatabase.__new__(ChromaVectorDatabase)
        db.ap = ap
        db.client = chromadb.Client(Settings(anonymized_telemetry=False))
        db._collections = {}
        db._runtime_cache_limit = 32
        db._fts = SQLiteFTSIndex(str(tmp_path_factory.mktemp('filter-fts') / 'fts.sqlite3'))
        db._fts_synced_collections = set()
    else:
        db = QdrantVectorDatabase.__new__(QdrantVectorDatabase)
        db.ap = ap
        db.client = AsyncQdrantClient(':memory:')
        db._collections = set()
        db._runtime_cache_limit = 32
    yield db
    run_async(db.close())


async def exercise(db, rows, raw, operation='all'):
    """Compare IDs, not ANN order; k/limit exceed the whole collection size."""
    collection = 'hypothesis3438'
    ids = [str(UUID(int=i + 1)) for i in range(len(rows))]
    expected = {uid for uid, row in zip(ids, rows) if matches(row, raw)}
    await db.add_embeddings(collection, ids, [[1.0, 0.0]] * len(rows), rows)
    try:
        if operation in ('all', 'search'):
            result = await db.search(collection, [1.0, 0.0], k=len(rows) + 1, filter=raw)
            assert set(result['ids'][0]) == expected
        if operation in ('all', 'list'):
            items, total = await db.list_by_filter(collection, raw, limit=len(rows) + 1)
            assert {item['id'] for item in items} == expected
            assert total == -1 or total == len(expected)
        if operation in ('all', 'delete'):
            deleted = await db.delete_by_filter(collection, raw or {})
            if isinstance(db, ChromaVectorDatabase) and all(cond == {'$nin': []} for cond in (raw or {}).values()):
                assert deleted == 0
                expected = set()
            items, _ = await db.list_by_filter(collection, limit=len(rows) + 1)
            assert {item['id'] for item in items} == set(ids) - expected
    finally:
        await db.delete_collection(collection)


@FAST
@given(rows=RECORDS, data=st.data())
def test_backend_differential(backend, rows, data):
    run_async(exercise(backend, rows, data.draw(filters())))


@pytest.mark.parametrize('operation', ['search', 'list', 'delete'])
@FAST
@example(workspace='', file_id='', scores=[0])
@given(workspace=STRINGS, file_id=STRINGS, scores=st.lists(st.integers(-3, 3), min_size=1, max_size=3))
def test_workspace_file_isolation(backend, operation, workspace, file_id, scores):
    rows = [
        {'workspace_id': w, 'file_id': f, 'score': score}
        for w in (workspace, workspace + '!')
        for f in (file_id, file_id + '!')
        for score in scores
    ]
    run_async(exercise(backend, rows, {'workspace_id': workspace, 'file_id': file_id}, operation))


@pytest.mark.parametrize('operation', ['search', 'list', 'delete'])
@pytest.mark.parametrize(
    'raw',
    [
        {'file_id': {'$in': []}},
        {'file_id': {'$nin': []}},
        {'file_id': {'$gte': 0, '$lte': 0}},
        {'file_id': {'$nin': [], '$eq': 1}},
        {'file_id': {'$in': [], '$eq': 0}},
    ],
)
def test_canonical_edge_shapes(backend, operation, raw):
    run_async(exercise(backend, [{'file_id': 0}], raw, operation))


@pytest.mark.parametrize('raw', [{}, {'file_id': {'$nin': []}}])
def test_match_all_filters(backend, raw):
    run_async(exercise(backend, [{'file_id': 'a'}, {'file_id': 'b'}], raw))


@pytest.mark.parametrize('op', OPS)
@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
def test_qdrant_rejects_non_finite_float(op, value):
    operand = [1, value] if op in ('$in', '$nin') else value
    with pytest.raises(ValueError, match='finite'):
        _build_qdrant_filter({'score': {op: operand}})


@pytest.mark.parametrize('op', ['$ne', '$nin'])
def test_missing_negative_predicate(backend, op):
    raw = {'score': {op: [0] if op == '$nin' else 0}}
    run_async(exercise(backend, [{'file_id': '0'}], raw))


@pytest.mark.parametrize('op', ('$eq', '$ne', '$in', '$nin'))
@FAST
@example(value=0.0)
@given(value=st.floats(min_value=-1, max_value=1, allow_nan=False, allow_infinity=False))
def test_float_predicates(backend, op, value):
    wanted = [value, 2.5] if op in ('$in', '$nin') else value
    raw = {'score': wanted if op == '$eq' else {op: wanted}}
    rows = [{'score': value}, {'score': 2.5}, {'score': 3.5}, {'file_id': 'missing-score'}]
    run_async(exercise(backend, rows, raw))


@pytest.fixture(scope='module')
def sql_engine():
    engine = create_engine('sqlite://')
    # Same column names, SQL types and tenant primary key as PgVectorEntry.
    # Vector payload/check are irrelevant to predicate execution in SQLite.
    with engine.begin() as conn:
        conn.execute(
            text("""CREATE TABLE langbot_vectors (
            workspace_uuid VARCHAR(36), knowledge_base_uuid VARCHAR(255), vector_id VARCHAR(255),
            embedding_dimension INTEGER NOT NULL, embedding TEXT NOT NULL,
            text TEXT, file_id VARCHAR(255), chunk_uuid VARCHAR(255),
            PRIMARY KEY (workspace_uuid, knowledge_base_uuid, vector_id))""")
        )
    yield engine
    engine.dispose()


def sql_matches(conn, raw, scope=None):
    statement = select(PgVectorEntry.vector_id).where(*_build_pg_conditions(raw))
    if scope:
        statement = statement.where(*PgVectorDatabase._scope_conditions(scope))
    return set(conn.execute(statement).scalars())


@FAST
@given(values=st.lists(STRINGS, min_size=1, max_size=6), raw=filters(sql=True))
@example(values=['0'], raw={'file_id': {'$in': []}})
@example(values=['0'], raw={'file_id': {'$nin': []}})
def test_pg_conditions_differential(sql_engine, values, raw):
    rows = [{'file_id': value, 'text': value, 'uuid': value} for value in values]
    with sql_engine.begin() as conn:
        conn.execute(delete(PgVectorEntry))
        for i, row in enumerate(rows):
            conn.execute(
                text('INSERT INTO langbot_vectors VALUES (:w, :k, :id, 2, :v, :t, :f, :u)'),
                {
                    'w': 'w',
                    'k': 'k',
                    'id': str(i),
                    'v': '[1,0]',
                    't': row['text'],
                    'f': row['file_id'],
                    'u': row['uuid'],
                },
            )
        assert sql_matches(conn, raw) == {str(i) for i, row in enumerate(rows) if matches(row, raw)}


@FAST
@given(workspace=STRINGS, file_id=STRINGS)
def test_pg_scoped_query_and_delete(sql_engine, workspace, file_id):
    scope = PgVectorScope(workspace_uuid='w' + workspace, knowledge_base_uuid='kb')
    with sql_engine.begin() as conn:
        conn.execute(delete(PgVectorEntry))
        for i, (w, f) in enumerate(
            (w, f) for w in (scope.workspace_uuid, scope.workspace_uuid + '!') for f in (file_id, file_id + '!')
        ):
            conn.execute(
                text('INSERT INTO langbot_vectors VALUES (:w, :k, :id, 2, :v, :t, :f, :u)'),
                {'w': w, 'k': 'kb', 'id': str(i), 'v': '[1,0]', 't': '', 'f': f, 'u': str(i)},
            )
        raw = {'file_id': file_id}
        assert sql_matches(conn, raw, scope) == {'0'}
        conn.execute(
            delete(PgVectorEntry).where(*PgVectorDatabase._scope_conditions(scope), *_build_pg_conditions(raw))
        )
        assert sql_matches(conn, {}) == {'1', '2', '3'}


@pytest.mark.parametrize('op', ['$ne', '$nin'])
@pytest.mark.xfail(strict=True, raises=AssertionError, reason='SQL NULL is excluded by != and NOT IN')
def test_pg_missing_negative_predicate(sql_engine, op):
    with sql_engine.begin() as conn:
        conn.execute(delete(PgVectorEntry))
        conn.execute(text("INSERT INTO langbot_vectors VALUES ('w', 'k', '0', 2, '[1,0]', NULL, NULL, NULL)"))
        raw = {'file_id': {op: ['0'] if op == '$nin' else '0'}}
        assert matches({}, raw)
        assert sql_matches(conn, raw) == {'0'}


@BUILDERS
@given(value=st.one_of(STRINGS, st.integers(-100, 100), st.floats(-100, 100, allow_nan=False)), op=st.sampled_from(OPS))
@example(value='"\\汉[]{}|*', op='$in')
def test_milvus_literals_and_aliases(value, op):
    values = [value] if op in ('$in', '$nin') else value
    expr = _build_milvus_expr({'uuid': {op: values}, 'file_id': 'keep', 'unsupported': 'drop'})
    first, second = expr.rsplit(' and ', 1)
    assert second == 'file_id == "keep"'
    symbol = {
        '$eq': '==',
        '$ne': '!=',
        '$gt': '>',
        '$gte': '>=',
        '$lt': '<',
        '$lte': '<=',
        '$in': 'in',
        '$nin': 'not in',
    }[op]
    assert first.startswith(f'chunk_uuid {symbol} ')
    # Parse just the emitted literal with an independent grammar for \\" / \\\\.
    token = first.split(' ', 3 if op == '$nin' else 2)[-1]
    if op in ('$in', '$nin'):
        token = token[1:-1]
    if isinstance(value, str):
        assert re.fullmatch(r'"(?:[^"\\]|\\["\\])*"', token)
        assert re.sub(r'\\(["\\])', r'\1', token[1:-1]) == value
    else:
        assert float(token) == value


@pytest.mark.parametrize('op', ['$in', '$nin'])
def test_milvus_empty_sets(op):
    assert _build_milvus_expr({'uuid': {op: []}}) == f'chunk_uuid {"in" if op == "$in" else "not in"} []'


@BUILDERS
@given(
    values=st.lists(st.one_of(STRINGS, st.integers(-100, 100)), min_size=1, max_size=4),
    op=st.sampled_from(['$eq', '$ne', '$in', '$nin']),
)
@example(values=['', '%', '"\\汉[]{}*%|@:'], op='$in')
def test_valkey_tag_roundtrip(values, op):
    db = ValkeySearchVectorDatabase.__new__(ValkeySearchVectorDatabase)
    wanted = values if op in ('$in', '$nin') else values[0]
    query = db._triples_to_ft({'file_id': {op: wanted}, 'uuid': 'ignored', 'workspace_id': 'ignored'})
    prefix = '-@file_id:{' if op in ('$ne', '$nin') else '@file_id:{'
    assert query.startswith(prefix) and query.endswith('}')
    body = query[len(prefix) : -1]
    # Split only on unescaped union delimiters; unescape before percent decoding.
    tokens = re.findall(r'(?:\\.|[^\\|])+', body)
    unescaped = [re.sub(r'\\(.)', r'\1', token) for token in tokens]
    decoded = ['' if token == '%' else unquote(token) for token in unescaped]
    expected = list(map(str, values)) if op in ('$in', '$nin') else [str(wanted)]
    assert decoded == expected


@BUILDERS
@given(value=st.integers(-100, 100), op=st.sampled_from(['$gt', '$gte', '$lt', '$lte']))
def test_valkey_numeric_ranges(value, op):
    db = ValkeySearchVectorDatabase.__new__(ValkeySearchVectorDatabase)
    query = db._triples_to_ft({'file_id': {op: value}})
    bounds = re.fullmatch(r'@file_id:\[(\()?(-inf|[-0-9.]+) (\()?(\+inf|[-0-9.]+)\]', query)
    assert bounds, query
    low_open, low, high_open, high = bounds.groups()
    for probe in (value - 1, value, value + 1):
        actual = (probe > float(low) if low_open else probe >= float(low)) and (
            probe < float(high) if high_open else probe <= float(high)
        )
        assert actual == matches({'file_id': probe}, {'file_id': {op: value}})


@BUILDERS
@given(value=STRINGS)
def test_unsupported_field_stripping(value):
    assert _build_milvus_expr({'workspace_id': value}) == ''
    assert _build_pg_conditions({'workspace_id': value}) == []
    db = ValkeySearchVectorDatabase.__new__(ValkeySearchVectorDatabase)
    assert db._triples_to_ft({'workspace_id': value, 'uuid': value}) == ''


def test_valkey_empty_list_and_empty_string():
    db = ValkeySearchVectorDatabase.__new__(ValkeySearchVectorDatabase)
    assert db._triples_to_ft({'file_id': {'$nin': []}}) == ''
    assert db._triples_to_ft({'file_id': {'$nin': [], '$eq': ''}}) == db._triples_to_ft({'file_id': ''})
    assert db._triples_to_ft({'file_id': {'$nin': ['']}}) == f'-{db._triples_to_ft({"file_id": ""})}'

    # No client is configured: match-none must short-circuit before any I/O.
    raw = {'file_id': {'$in': [], '$eq': ''}}
    assert db._triples_to_ft(raw) is None
    assert db._triples_to_ft({'file_id': {'$in': ['']}}) == db._triples_to_ft({'file_id': ''})

    async def exercise_match_none():
        assert (await db.search('unused', [1.0, 0.0], filter=raw))['ids'] == [[]]
        assert await db.list_by_filter('unused', raw) == ([], 0)
        assert await db.delete_by_filter('unused', raw) == 0

    run_async(exercise_match_none())


@pytest.mark.parametrize('op', OPS)
def test_numeric_operator_boundaries(backend, op):
    raw = {'score': {op: [0] if op in ('$in', '$nin') else 0}}
    run_async(exercise(backend, [{'score': n} for n in (-1, 0, 1)], raw))
