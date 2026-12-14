from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [404, 503])
async def test_qdrant_only_ignores_a_missing_collection(status):
    pytest.importorskip('qdrant_client')
    from qdrant_client.http.exceptions import UnexpectedResponse
    from langbot.pkg.vector.vdbs.qdrant import QdrantVectorDatabase

    db = object.__new__(QdrantVectorDatabase)
    db.client = AsyncMock()
    db._collections = {'ports'}
    db.client.delete_collection.side_effect = UnexpectedResponse(status, 'fixture', b'', {})
    if status == 404:
        await db.delete_collection('ports')
        assert not db._collections
    else:
        with pytest.raises(UnexpectedResponse):
            await db.delete_collection('ports')
        assert db._collections == {'ports'}


@pytest.mark.asyncio
@pytest.mark.parametrize('error', ['NOPERM this user has no permissions', 'Index ports not found', None])
async def test_valkey_only_purges_hashes_after_dropping_index(monkeypatch, error):
    from langbot.pkg.vector.vdbs import valkey_search

    class RequestError(Exception):
        pass

    ft = AsyncMock()
    monkeypatch.setattr(valkey_search, 'ft', ft, raising=False)
    monkeypatch.setattr(valkey_search, 'RequestError', RequestError, raising=False)
    if error:
        ft.dropindex.side_effect = RequestError(error)
    db = object.__new__(valkey_search.ValkeySearchVectorDatabase)
    client = AsyncMock()
    db.ap = MagicMock()
    db._ensured_indexes = set()
    db._runtime_cache_limit = 8
    db._ensure_client = AsyncMock(return_value=client)
    index = db._index_name('ports')
    db._ensured_indexes.add(index)
    if error and error.startswith('NOPERM'):
        with pytest.raises(RequestError, match='NOPERM'):
            await db.delete_collection('ports')
        client.scan.assert_not_awaited()
    else:
        client.scan.return_value = (b'0', [b'chunk'])
        await db.delete_collection('ports')
        client.delete.assert_awaited_once_with([b'chunk'])
        assert index not in db._ensured_indexes
