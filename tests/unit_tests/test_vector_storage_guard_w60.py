"""High-signal mutation guards for vector, RAG, and S3 storage boundaries."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.rag.knowledge.kbmgr import RAGManager
from langbot.pkg.storage.providers.s3storage import S3StorageProvider
from langbot.pkg.workspace.errors import WorkspaceInvariantError
from langbot.pkg.vector.filter_utils import normalize_filter, strip_unsupported_fields
from langbot.pkg.vector.vdb import (
    remember_bounded_mapping,
    remember_bounded_set,
    runtime_cache_limit,
)
from langbot.pkg.vector.vdbs.chroma import (
    _bm25_rank_documents,
    _extract_lexical_terms,
    _normalize_ascii_token,
)
from langbot.pkg.vector.vdbs.milvus import _build_milvus_expr, _milvus_literal, MilvusVectorDatabase
from langbot.pkg.vector.vdbs.pgvector_db import PgVectorDatabase, PgVectorScope, _build_pg_conditions
from langbot.pkg.vector.vdbs.qdrant import _build_qdrant_filter
from langbot.pkg.vector.vdbs.seekdb import SeekDBVectorDatabase


def test_runtime_cache_limit_normalizes_invalid_and_small_values():
    assert runtime_cache_limit(SimpleNamespace(instance_config=SimpleNamespace(data={}))) == 1024
    assert runtime_cache_limit(
        SimpleNamespace(instance_config=SimpleNamespace(data={'vdb': {'runtime_cache_limit': '0'}}))
    ) == 1
    assert runtime_cache_limit(
        SimpleNamespace(instance_config=SimpleNamespace(data={'vdb': {'runtime_cache_limit': 'not-an-int'}}))
    ) == 1024


def test_bounded_caches_refresh_existing_keys_before_eviction():
    mapping = {'old': 1, 'keep': 2}
    remember_bounded_mapping(mapping, 'old', 3, 2)
    assert mapping == {'keep': 2, 'old': 3}
    remember_bounded_mapping(mapping, 'new', 4, 2)
    assert mapping == {'old': 3, 'new': 4}

    values = {'old', 'keep'}
    remember_bounded_set(values, 'new', 2)
    assert len(values) == 2
    assert 'new' in values
    remember_bounded_set(values, 'new', 2)
    assert len(values) == 2


def test_filter_normalization_and_alias_stripping_keep_operator_values():
    triples = normalize_filter({'file_id': 'file-a', 'uuid': {'$in': ['chunk-a', 'chunk-b']}})
    assert triples == [
        ('file_id', '$eq', 'file-a'),
        ('uuid', '$in', ['chunk-a', 'chunk-b']),
    ]
    assert strip_unsupported_fields(
        triples + [('ignored', '$eq', 'x')],
        {'file_id', 'chunk_uuid'},
        {'uuid': 'chunk_uuid'},
    ) == [
        ('file_id', '$eq', 'file-a'),
        ('chunk_uuid', '$in', ['chunk-a', 'chunk-b']),
    ]
    with pytest.raises(ValueError, match='Unsupported filter operator'):
        normalize_filter({'file_id': {'$contains': 'x'}})


def test_chroma_lexical_extraction_prioritizes_distinctive_terms_and_falls_back():
    assert _normalize_ascii_token("O'Reilly's") == "o'reilly"
    assert _extract_lexical_terms('the retrieval API v2') == ['retrieval', 'v2', 'api']
    assert _extract_lexical_terms('   ') == []
    assert _extract_lexical_terms('你好世界')[:3] == ['你好世界', '你好', '好世']


def test_chroma_bm25_exact_phrase_wins_and_distances_are_normalized():
    ids, metas, docs, distances = _bm25_rank_documents(
        'vector search',
        ['vector', 'search'],
        ['exact', 'partial', 'none'],
        ['vector search', 'vector vector', 'unrelated'],
        [{'rank': 1}, {'rank': 2}, {'rank': 3}],
        2,
    )
    assert ids == ['exact', 'partial']
    assert metas == [{'rank': 1}, {'rank': 2}]
    assert docs == ['vector search', 'vector vector']
    assert distances == [0.0, 1.0]
    assert _bm25_rank_documents('vector', ['vector'], [], [], [], 5) == ([], [], [], [])
    assert _bm25_rank_documents('vector', ['vector'], ['a'], ['vector'], [{}], 0) == ([], [], [], [])


def test_milvus_expression_handles_aliases_numeric_literals_and_escaping():
    assert _build_milvus_expr(
        {'uuid': {'$in': ['a', 'b']}, 'file_id': {'$gte': 3}, 'ignored': 'x'}
    ) == 'chunk_uuid in ["a", "b"] and file_id >= 3'
    assert _milvus_literal(r'C:\tmp\fixture') == '"C:\\\\tmp\\\\fixture"'
    assert _milvus_literal('test "quoted"') == '"test \\\"quoted\\\""'
    assert MilvusVectorDatabase._normalize_collection_name('123-a') == 'kb_123_a'
    assert MilvusVectorDatabase._normalize_collection_name('_fixture') == '_fixture'


def test_pgvector_scope_and_dimension_allowlist_reject_unsafe_boundaries():
    scope = PgVectorScope('  workspace-a ', ' kb-a ', 384)
    assert scope.workspace_uuid == 'workspace-a'
    assert scope.knowledge_base_uuid == 'kb-a'
    assert scope.embedding_dimension == 384
    assert PgVectorDatabase._normalize_allowed_dimensions([384, 768]) == frozenset({384, 768})
    for value in (None, [], [0], [True], [383]):
        with pytest.raises(ValueError):
            PgVectorDatabase._normalize_allowed_dimensions(value)
    with pytest.raises(ValueError, match='workspace_uuid'):
        PgVectorScope(' ', 'kb-a')
    with pytest.raises(ValueError, match='embedding_dimension'):
        PgVectorScope('ws', 'kb', True)


def test_pgvector_conditions_use_backend_alias_and_each_comparison_operator():
    conditions = _build_pg_conditions(
        {
            'uuid': {'$eq': 'chunk-a'},
            'file_id': {'$ne': 'deleted'},
            'text': {'$in': ['one', 'two']},
        }
    )
    assert len(conditions) == 3
    compiled = str(conditions[0]) + ' | ' + str(conditions[1]) + ' | ' + str(conditions[2])
    assert 'chunk_uuid' in compiled
    assert 'file_id' in compiled
    assert 'text' in compiled


def test_qdrant_filter_separates_positive_and_negative_conditions():
    result = _build_qdrant_filter(
        {'file_id': 'file-a', 'status': {'$ne': 'deleted'}, 'created_at': {'$lte': 10}}
    )
    assert len(result.must) == 2
    assert len(result.must_not) == 1
    assert result.must[0].match.value == 'file-a'
    assert result.must[1].range.lte == 10
    assert result.must_not[0].match.value == 'deleted'


def test_seekdb_normalizes_collection_names_and_json_safe_values():
    db = object.__new__(SeekDBVectorDatabase)
    db.ap = SimpleNamespace(logger=Mock())
    assert db._normalize_collection_name('kb/a-b') == 'kb_a_b'
    assert db._normalize_collection_name('safe_name') == 'safe_name'
    assert db._json_safe({'decimal': Decimal('1.25'), 'tuple': (1, 2)}) == {
        'decimal': 1.25,
        'tuple': [1, 2],
    }


def test_rag_manager_invalidates_cached_runtime_on_generation_change():
    manager = RAGManager(SimpleNamespace())
    first = ExecutionContext('instance-a', 'workspace-a', 1)
    runtime = SimpleNamespace(execution_context=first, get_uuid=lambda: 'kb-a')
    manager._cache_runtime(runtime)
    assert manager.knowledge_bases[('workspace-a', 'kb-a')] is runtime
    manager._observe_execution_context(ExecutionContext('instance-a', 'workspace-a', 2))
    assert manager.knowledge_bases == {}
    with pytest.raises(WorkspaceInvariantError, match='rolled back'):
        manager._observe_execution_context(first)
    assert RAGManager._to_i18n_name('fixture') == {'en_US': 'fixture', 'zh_Hans': 'fixture'}
    existing = {'en_US': 'Fixture', 'zh_Hans': '夹具'}
    assert RAGManager._to_i18n_name(existing) is existing


class _Body:
    def __init__(self, value: bytes):
        self.value = value
        self.closed = False

    def read(self, size: int) -> bytes:
        return self.value[:size]

    def close(self) -> None:
        self.closed = True


class _S3Client:
    def __init__(self, response):
        self.response = response

    def get_object(self, **kwargs):
        return self.response


def test_s3_load_sync_closes_body_and_enforces_declared_and_actual_limits():
    provider = object.__new__(S3StorageProvider)
    provider.bucket_name = 'fixture-bucket'
    body = _Body(b'fixture-bytes')
    provider.s3_client = _S3Client({'Body': body, 'ContentLength': 13})
    assert provider._load_sync('fixture-key', 13) == b'fixture-bytes'
    assert body.closed

    oversized = _Body(b'fixture')
    provider.s3_client = _S3Client({'Body': oversized, 'ContentLength': 99})
    with pytest.raises(ValueError, match='3-byte read limit'):
        provider._load_sync('fixture-key', 3)
    assert oversized.closed

    unknown_size = _Body(b'1234')
    provider.s3_client = _S3Client({'Body': unknown_size})
    with pytest.raises(ValueError, match='3-byte read limit'):
        provider._load_sync('fixture-key', 3)
    assert unknown_size.closed


def test_s3_ensure_bucket_creates_only_for_not_found():
    provider = object.__new__(S3StorageProvider)
    provider.bucket_name = 'fixture-bucket'
    provider.ap = SimpleNamespace(logger=Mock())
    created = []

    class MissingClient:
        def head_bucket(self, **kwargs):
            raise ClientError({'Error': {'Code': '404'}}, 'HeadBucket')

        def create_bucket(self, **kwargs):
            created.append(kwargs)

    provider.s3_client = MissingClient()
    provider._ensure_bucket()
    assert created == [{'Bucket': 'fixture-bucket'}]
