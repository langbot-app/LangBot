"""Unit tests for the Valkey Search VDB backend's pure helpers.

These tests exercise the filter-to-FT mapping, float32 packing, tag/text
escaping, FT.SEARCH reply parsing and the import guard.  They run in the fast
CI lane and require NO running Valkey server.
"""

from __future__ import annotations

import asyncio
import struct
from importlib import import_module
from unittest.mock import AsyncMock

import pytest


def get_valkey_module():
    """Lazy import of the valkey_search backend module."""
    return import_module('langbot.pkg.vector.vdbs.valkey_search')


def make_backend():
    """Construct a backend instance without running its __init__.

    The constructor needs a live ``ap`` + config; for pure-helper tests we
    only need a bare instance with the attributes the helpers touch.
    """
    mod = get_valkey_module()
    backend = object.__new__(mod.ValkeySearchVectorDatabase)
    # _ensure_client serializes creation through this lock; set it here since
    # __init__ (which normally creates it) is bypassed.
    backend._client_lock = asyncio.Lock()
    backend._runtime_cache_limit = 1024
    return backend


class TestFloat32Packing:
    """Tests for _pack_vector little-endian float32 packing."""

    def test_pack_round_trips(self):
        mod = get_valkey_module()
        vec = [0.1, -2.5, 3.0, 4.25]
        packed = mod.ValkeySearchVectorDatabase._pack_vector(vec)
        assert isinstance(packed, bytes)
        assert len(packed) == 4 * len(vec)
        unpacked = list(struct.unpack(f'<{len(vec)}f', packed))
        for original, restored in zip(vec, unpacked):
            assert restored == pytest.approx(original, rel=1e-6)

    def test_pack_is_little_endian(self):
        mod = get_valkey_module()
        packed = mod.ValkeySearchVectorDatabase._pack_vector([1.0])
        assert packed == struct.pack('<f', 1.0)


class TestTagEscaping:
    """Tests for _escape_tag."""

    def test_escapes_special_chars(self):
        mod = get_valkey_module()
        escaped = mod.ValkeySearchVectorDatabase._escape_tag('a-b c.d')
        assert '\\-' in escaped
        assert '\\ ' in escaped
        assert '\\.' in escaped

    def test_plain_value_unchanged(self):
        mod = get_valkey_module()
        assert mod.ValkeySearchVectorDatabase._escape_tag('abc123') == 'abc123'


class TestFileIdEncoding:
    """Tests for _encode_file_id (FT-unsafe char percent-encoding)."""

    def test_uuid_is_noop(self):
        mod = get_valkey_module()
        fid = '550e8400-e29b-41d4-a716-446655440000'
        assert mod.ValkeySearchVectorDatabase._encode_file_id(fid) == fid

    def test_encodes_braces_star_and_percent(self):
        mod = get_valkey_module()
        enc = mod.ValkeySearchVectorDatabase._encode_file_id('a{b}c*d%e')
        # '{'=7B '}'=7D '*'=2A '%'=25
        assert enc == 'a%7Bb%7Dc%2Ad%25e'
        # No raw FT-unsafe char survives.
        assert all(ch not in enc for ch in '{}*')

    def test_encoding_is_deterministic_and_collision_safe(self):
        mod = get_valkey_module()
        enc = mod.ValkeySearchVectorDatabase._encode_file_id
        # A literal "%7B" must not collide with an encoded "{".
        assert enc('{') != enc('%7B')
        assert enc('{') == '%7B'
        assert enc('%7B') == '%257B'

    def test_filter_encodes_unsafe_chars_in_tag_query(self):
        backend = make_backend()
        # The emitted TAG query must contain the encoded form, never raw braces.
        frag = backend._triples_to_ft({'file_id': 'x}y{z*'})
        assert '7D' in frag and '7B' in frag and '2A' in frag
        # No raw '*' from the value, and exactly one opening/closing brace (the
        # TAG-clause delimiters) — the value's own braces were encoded away.
        assert '*' not in frag
        assert frag.count('{') == 1 and frag.count('}') == 1
        assert frag.startswith('@file_id:{') and frag.endswith('}')

    def test_filter_in_operator_encodes_each_value(self):
        backend = make_backend()
        frag = backend._triples_to_ft({'file_id': {'$in': ['a*b', 'c}d']}})
        assert '2A' in frag and '7D' in frag
        assert '*' not in frag


class TestFilterToFt:
    """Tests for _triples_to_ft filter mapping (all 8 operators)."""

    def test_empty_filter_returns_empty_string(self):
        backend = make_backend()
        assert backend._triples_to_ft(None) == ''
        assert backend._triples_to_ft({}) == ''

    def test_eq_tag(self):
        backend = make_backend()
        assert backend._triples_to_ft({'file_id': 'abc'}) == '@file_id:{abc}'

    def test_explicit_eq_tag(self):
        backend = make_backend()
        assert backend._triples_to_ft({'file_id': {'$eq': 'abc'}}) == '@file_id:{abc}'

    def test_ne_tag(self):
        backend = make_backend()
        assert backend._triples_to_ft({'file_id': {'$ne': 'abc'}}) == '-@file_id:{abc}'

    def test_in_tag(self):
        backend = make_backend()
        assert backend._triples_to_ft({'file_id': {'$in': ['a', 'b']}}) == '@file_id:{a|b}'

    def test_nin_tag(self):
        backend = make_backend()
        assert backend._triples_to_ft({'file_id': {'$nin': ['a', 'b']}}) == '-@file_id:{a|b}'

    def test_numeric_range_operators(self):
        backend = make_backend()
        # file_id is the only indexed field; numeric ops still render via the
        # generic range fragment, so use file_id to keep the field supported.
        # Values are cast to float (defensive against non-numeric input and a
        # future NUMERIC field becoming an injection surface).
        assert backend._triples_to_ft({'file_id': {'$gt': 5}}) == '@file_id:[(5.0 +inf]'
        assert backend._triples_to_ft({'file_id': {'$gte': 5}}) == '@file_id:[5.0 +inf]'
        assert backend._triples_to_ft({'file_id': {'$lt': 5}}) == '@file_id:[-inf (5.0]'
        assert backend._triples_to_ft({'file_id': {'$lte': 5}}) == '@file_id:[-inf 5.0]'

    def test_numeric_range_rejects_non_numeric(self):
        backend = make_backend()
        # A non-numeric range value fails closed rather than interpolating raw.
        with pytest.raises((ValueError, TypeError)):
            backend._triples_to_ft({'file_id': {'$gt': 'not-a-number'}})

    def test_unsupported_field_dropped(self):
        backend = make_backend()
        # Non-indexed fields are dropped (returns empty expression).
        assert backend._triples_to_ft({'some_other_field': 'x'}) == ''

    def test_multiple_supported_conditions_anded(self):
        backend = make_backend()
        # Multiple conditions on an indexed field are joined with a space (AND).
        result = backend._triples_to_ft({'file_id': {'$in': ['a', 'b'], '$ne': 'c'}})
        assert result == '@file_id:{a|b} -@file_id:{c}'

    @pytest.mark.parametrize('bad_value', [True, False, float('nan'), float('inf'), float('-inf')])
    @pytest.mark.parametrize('op', ['$gt', '$gte', '$lt', '$lte'])
    def test_numeric_range_rejects_bool_and_non_finite(self, op, bad_value):
        backend = make_backend()
        try:
            backend._triples_to_ft({'file_id': {op: bad_value}})
        except ValueError:
            pass
        else:
            raise AssertionError('Valkey numeric filter silently accepted invalid bound')

    @pytest.mark.parametrize('empty_seq', [[], (), set()])
    def test_empty_in_returns_match_none_and_empty_nin_is_omitted(self, empty_seq):
        backend = make_backend()
        assert backend._triples_to_ft({'file_id': {'$in': empty_seq}}) is None
        assert backend._triples_to_ft({'file_id': {'$nin': empty_seq}}) == ''

    @pytest.mark.parametrize('op', ['$in', '$nin'])
    @pytest.mark.parametrize('bad_value', ['abc', 42, {'a': 1}])
    def test_in_and_nin_reject_non_collection_operands(self, op, bad_value):
        backend = make_backend()
        try:
            backend._triples_to_ft({'file_id': {op: bad_value}})
        except ValueError as exc:
            assert 'requires a list/tuple/set' in str(exc)
        else:
            raise AssertionError('Valkey $in/$nin silently accepted non-collection operand')


class TestTextEscaping:
    """Tests for _escape_text full-text escaping."""

    def test_escapes_ft_special_chars(self):
        mod = get_valkey_module()
        escaped = mod.ValkeySearchVectorDatabase._escape_text('hello@world|test')
        assert '\\@' in escaped
        assert '\\|' in escaped


class TestReplyToChroma:
    """Tests for _reply_to_chroma FT.SEARCH reply parsing."""

    def test_parses_knn_reply(self):
        backend = make_backend()
        # glide returns [total, {key: {field: value}}]
        reply = [
            2,
            {
                b'kb:col1:id1': {
                    b'distance': b'0.10',
                    b'document': b'hello',
                    b'metadata_json': b'{"file_id": "f1"}',
                },
                b'kb:col1:id2': {
                    b'distance': b'0.25',
                    b'document': b'world',
                    b'metadata_json': b'{"file_id": "f2"}',
                },
            },
        ]
        result = backend._reply_to_chroma('idx:col1', reply, has_distance=True)
        assert result['ids'][0] == ['id1', 'id2']
        assert result['distances'][0] == [pytest.approx(0.10), pytest.approx(0.25)]
        assert result['metadatas'][0][0] == {'file_id': 'f1'}
        assert result['metadatas'][0][1] == {'file_id': 'f2'}

    def test_empty_reply(self):
        backend = make_backend()
        result = backend._reply_to_chroma('idx:col1', [0, {}], has_distance=True)
        assert result == {'ids': [[]], 'metadatas': [[]], 'distances': [[]]}

    def test_malformed_reply(self):
        backend = make_backend()
        result = backend._reply_to_chroma('idx:col1', [], has_distance=True)
        assert result == {'ids': [[]], 'metadatas': [[]], 'distances': [[]]}

    def test_text_search_reply_no_distance(self):
        backend = make_backend()
        reply = [
            1,
            {
                b'kb:col1:id1': {
                    b'document': b'hello',
                    b'metadata_json': b'{"file_id": "f1"}',
                },
            },
        ]
        result = backend._reply_to_chroma('idx:col1', reply, has_distance=False)
        assert result['ids'][0] == ['id1']
        assert result['distances'][0] == [0.0]


class TestImportGuard:
    """Tests for the ImportError guard when glide is unavailable."""

    def test_constructor_raises_when_unavailable(self, monkeypatch):
        mod = get_valkey_module()
        monkeypatch.setattr(mod, 'VALKEY_SEARCH_AVAILABLE', False)
        with pytest.raises(ImportError, match="'valkey' extra"):
            mod.ValkeySearchVectorDatabase(ap=None)


class TestSupportedSearchTypes:
    """Tests for supported_search_types."""

    def test_supports_vector_full_text_hybrid(self):
        mod = get_valkey_module()
        from langbot.pkg.vector.vdb import SearchType

        types = mod.ValkeySearchVectorDatabase.supported_search_types()
        assert SearchType.VECTOR in types
        assert SearchType.FULL_TEXT in types
        assert SearchType.HYBRID in types


class TestDeleteByFilterGuard:
    """Regression tests for the delete_by_filter mass-deletion guard.

    A non-empty filter referencing only non-indexed fields must NOT fall back
    to match-all and wipe the whole collection: it must skip and return 0.
    """

    async def test_unsupported_only_filter_skips_and_returns_zero(self):
        backend = make_backend()
        # Make the client/index lookups succeed without a real server.
        backend._client = AsyncMock()
        backend.ap = type('Ap', (), {'logger': AsyncMock()})()
        backend._ensure_client = AsyncMock(return_value=backend._client)
        backend._index_exists = AsyncMock(return_value=True)
        # The deletion scan must never be reached for an unusable filter.
        backend._delete_search_results = AsyncMock(
            side_effect=AssertionError('_delete_search_results must not be called for an unusable filter')
        )

        # Filter references only a non-indexed field -> maps to no FT conditions.
        deleted = await backend.delete_by_filter('col1', {'some_other_field': 'x'})

        assert deleted == 0
        backend._client.delete.assert_not_called()

    async def test_supported_filter_deletes_matching_keys(self):
        backend = make_backend()
        backend._client = AsyncMock()
        backend.ap = type('Ap', (), {'logger': AsyncMock()})()
        backend._ensure_client = AsyncMock(return_value=backend._client)
        backend._index_exists = AsyncMock(return_value=True)
        backend._delete_search_results = AsyncMock(return_value=2)

        deleted = await backend.delete_by_filter('col1', {'file_id': 'f1'})

        assert deleted == 2
        backend._delete_search_results.assert_awaited_once_with(
            backend._client,
            backend._index_name('col1'),
            '@file_id:{f1}',
        )


class TestBatchedDelete:
    async def test_matching_keys_are_deleted_in_fixed_pages(self, monkeypatch):
        mod = get_valkey_module()
        backend = make_backend()
        client = AsyncMock()
        search = AsyncMock(
            side_effect=[
                [3, {b'key-1': {}, b'key-2': {}}],
                [1, {b'key-3': {}}],
            ]
        )
        monkeypatch.setattr(mod, '_DELETE_SCAN_BATCH', 2)
        monkeypatch.setattr(mod, 'FtSearchLimit', lambda offset, limit: (offset, limit), raising=False)
        monkeypatch.setattr(mod, 'FtSearchOptions', lambda **kwargs: kwargs, raising=False)
        monkeypatch.setattr(mod, 'ft', type('FT', (), {'search': search})(), raising=False)

        deleted = await backend._delete_search_results(client, 'idx:col1', '@file_id:{f1}')

        assert deleted == 3
        assert search.await_count == 2
        assert [call.args[3]['limit'] for call in search.await_args_list] == [(0, 2), (0, 2)]
        assert client.delete.await_args_list[0].args == (['key-1', 'key-2'],)
        assert client.delete.await_args_list[1].args == (['key-3'],)

    async def test_delete_rounds_have_a_hard_stop(self, monkeypatch):
        mod = get_valkey_module()
        backend = make_backend()
        client = AsyncMock()
        search = AsyncMock(return_value=[2, {b'key': {}}])
        monkeypatch.setattr(mod, '_DELETE_SCAN_BATCH', 1)
        monkeypatch.setattr(mod, '_MAX_DELETE_SCAN_ROUNDS', 2)
        monkeypatch.setattr(mod, 'FtSearchLimit', lambda offset, limit: (offset, limit), raising=False)
        monkeypatch.setattr(mod, 'FtSearchOptions', lambda **kwargs: kwargs, raising=False)
        monkeypatch.setattr(mod, 'ft', type('FT', (), {'search': search})(), raising=False)

        with pytest.raises(RuntimeError, match='exceeded 2 batches'):
            await backend._delete_search_results(client, 'idx:col1', '@file_id:{f1}')

        assert client.delete.await_count == 2


class TestClose:
    """Tests for the close() teardown."""

    async def test_close_resets_client_and_indexes(self):
        backend = make_backend()
        client = AsyncMock()
        backend._client = client
        backend.ap = type('Ap', (), {'logger': AsyncMock()})()
        backend._ensured_indexes = {'idx:col1'}

        await backend.close()

        client.close.assert_awaited_once()
        assert backend._client is None
        assert backend._ensured_indexes == set()

    async def test_close_is_noop_when_no_client(self):
        backend = make_backend()
        backend._client = None
        backend.ap = type('Ap', (), {'logger': AsyncMock()})()
        backend._ensured_indexes = set()
        # Should not raise.
        await backend.close()
        assert backend._client is None


class TestCredentialsBuild:
    """Tests for the auth-credential construction in _ensure_client."""

    def _prep_backend(self, mod, monkeypatch, *, username, password):
        backend = make_backend()
        backend._client = None
        backend._host = 'localhost'
        backend._port = 6379
        backend._db = 0
        backend._tls = False
        backend._username = username
        backend._password = password
        backend._request_timeout = 5000
        backend._ensured_indexes = set()
        warnings: list[str] = []
        backend.ap = type(
            'Ap',
            (),
            {
                'logger': type(
                    'L', (), {'info': lambda self, *a, **k: None, 'warning': lambda s, m, *a, **k: warnings.append(m)}
                )()
            },
        )()

        created = {}

        class _FakeClient:
            @staticmethod
            async def create(conf):
                created['conf'] = conf
                return AsyncMock()

        cred_calls: list[dict] = []

        def _fake_credentials(**kwargs):
            cred_calls.append(kwargs)
            return ('CRED', kwargs)

        # These names are absent when the optional valkey-glide dependency is
        # unavailable (for example, on Windows), so allow the test doubles to
        # create them on the module.
        monkeypatch.setattr(mod, 'GlideClient', _FakeClient, raising=False)
        monkeypatch.setattr(mod, 'ServerCredentials', _fake_credentials, raising=False)
        monkeypatch.setattr(mod, 'GlideClientConfiguration', lambda **kw: kw, raising=False)
        monkeypatch.setattr(mod, 'NodeAddress', lambda *a, **k: ('node', a, k), raising=False)
        return backend, created, cred_calls, warnings

    async def test_username_without_password_fails_closed(self, monkeypatch):
        mod = get_valkey_module()
        backend, created, cred_calls, warnings = self._prep_backend(mod, monkeypatch, username='acluser', password=None)

        # A username without a password must fail closed rather than silently
        # connecting unauthenticated to a (potentially shared) Valkey instance.
        with pytest.raises(ValueError, match='without a password'):
            await backend._ensure_client()

        assert cred_calls == []  # ServerCredentials NOT constructed
        assert 'conf' not in created  # client never created

    async def test_password_builds_credentials(self, monkeypatch):
        mod = get_valkey_module()
        backend, created, cred_calls, warnings = self._prep_backend(
            mod, monkeypatch, username='acluser', password='secret'
        )

        await backend._ensure_client()

        assert len(cred_calls) == 1
        assert cred_calls[0] == {'password': 'secret', 'username': 'acluser'}
        assert created['conf']['credentials'] == ('CRED', {'password': 'secret', 'username': 'acluser'})


class TestPublicApiWireContracts:
    """Behavioral tests exercising public ValkeySearchVectorDatabase methods over a fake client."""

    @staticmethod
    def _wire_backend(mod, monkeypatch, search_reply=None):
        backend = make_backend()
        warnings: list[str] = []
        infos: list[str] = []
        backend.ap = type(
            'Ap',
            (),
            {
                'logger': type(
                    'L',
                    (),
                    {
                        'info': lambda self, msg, *a, **k: infos.append(msg),
                        'warning': lambda self, msg, *a, **k: warnings.append(msg),
                    },
                )()
            },
        )()
        backend._ensured_indexes = {'idx:col1'}
        backend._vector_weight_warned = False
        client = AsyncMock()
        backend._client = client

        captured: list[dict] = []

        async def fake_search(cli, index, query, options):
            captured.append({'client': cli, 'index': index, 'query': query, 'options': options})
            return search_reply if search_reply is not None else [0, {}]

        monkeypatch.setattr(
            mod,
            'ft',
            type('FT', (), {'search': staticmethod(fake_search), 'info': staticmethod(AsyncMock())})(),
            raising=False,
        )
        monkeypatch.setattr(mod, 'FtSearchLimit', lambda offset, limit: (offset, limit), raising=False)
        monkeypatch.setattr(mod, 'FtSearchOptions', lambda **kw: kw, raising=False)
        monkeypatch.setattr(
            mod, 'ReturnField', lambda field_identifier, alias=None: (field_identifier, alias), raising=False
        )
        return backend, client, captured, warnings

    async def test_vector_search_parenthesizes_negated_and_multi_term_prefilters(self, monkeypatch):
        mod = get_valkey_module()
        reply = [
            1,
            {
                b'kb:col1:chunk-1': {
                    b'distance': b'0.12',
                    b'document': b'doc text',
                    b'metadata_json': b'{"file_id": "f-keep"}',
                }
            },
        ]
        backend, _, captured, _ = self._wire_backend(mod, monkeypatch, search_reply=reply)

        res = await backend.search('col1', [1.0, 2.0], k=3, search_type='vector', filter={'file_id': {'$ne': 'f-drop'}})
        assert res['ids'] == [['chunk-1']]
        assert res['distances'][0] == [pytest.approx(0.12)]
        assert res['metadatas'] == [[{'file_id': 'f-keep'}]]
        assert captured[0]['query'] == r'(-@file_id:{f\-drop})=>[KNN 3 @vector $BLOB AS __vec_score]', (
            'negated single-term KNN pre-filter lost outer parentheses'
        )
        assert captured[0]['options']['params']['BLOB'] == struct.pack('<2f', 1.0, 2.0)

    async def test_hybrid_search_combines_filter_and_escaped_text_inside_parens(self, monkeypatch):
        mod = get_valkey_module()
        backend, _, captured, warnings = self._wire_backend(mod, monkeypatch)

        await backend.search(
            'col1',
            [0.5],
            k=4,
            search_type='hybrid',
            query_text='hello@world foo',
            filter={'file_id': 'a{b}'},
            vector_weight=0.7,
        )
        assert (
            captured[0]['query']
            == r'(@file_id:{a\%7Bb\%7D} @document:hello\@world @document:foo)=>[KNN 4 @vector $BLOB AS __vec_score]'
        )
        assert len(warnings) == 1

    async def test_empty_in_filter_short_circuits_search_list_and_delete_without_wire_calls(self, monkeypatch):
        mod = get_valkey_module()
        backend, client, captured, _ = self._wire_backend(mod, monkeypatch)

        assert await backend.search('col1', [1.0], filter={'file_id': {'$in': ()}}) == {
            'ids': [[]],
            'metadatas': [[]],
            'distances': [[]],
        }
        assert await backend.list_by_filter('col1', filter={'file_id': {'$in': []}}) == ([], 0)
        assert await backend.delete_by_filter('col1', filter={'file_id': {'$in': set()}}) == 0
        assert captured == []
        client.delete.assert_not_called()

    async def test_add_embeddings_rejects_mismatched_ids_before_ensuring_index(self, monkeypatch):
        mod = get_valkey_module()
        backend, client, _, _ = self._wire_backend(mod, monkeypatch)
        ensure_index = AsyncMock(
            side_effect=AssertionError('add_embeddings did not reject mismatched ids and embeddings lengths')
        )
        backend._ensure_index = ensure_index

        try:
            await backend.add_embeddings('col1', ['id1', 'id2'], [[1.0, 2.0]], [{}])
        except ValueError as exc:
            assert 'same length' in str(exc)
        else:
            raise AssertionError('add_embeddings did not reject mismatched ids and embeddings lengths')

        ensure_index.assert_not_awaited()
        client.exec.assert_not_awaited()

    async def test_add_embeddings_encodes_file_id_and_packs_vector_on_wire(self, monkeypatch):
        mod = get_valkey_module()
        backend, client, _, _ = self._wire_backend(mod, monkeypatch)

        class _FakeBatch:
            def __init__(self, is_atomic=False):
                self.is_atomic = is_atomic
                self.ops = []

            def hset(self, key, mapping):
                self.ops.append((key, mapping))

        monkeypatch.setattr(mod, 'Batch', _FakeBatch, raising=False)
        await backend.add_embeddings(
            'col1',
            ['doc-1'],
            [[1.0, -0.5]],
            [{'file_id': 'a{b}*c'}],
            documents=['body text'],
        )
        client.exec.assert_awaited_once()
        sent_batch = client.exec.await_args.args[0]
        assert sent_batch.ops == [
            (
                'kb:col1:doc-1',
                {
                    'vector': struct.pack('<2f', 1.0, -0.5),
                    'metadata_json': '{"file_id": "a{b}*c"}',
                    'file_id': 'a%7Bb%7D%2Ac',
                    'document': 'body text',
                },
            )
        ]
