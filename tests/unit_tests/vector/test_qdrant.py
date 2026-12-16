"""Collection cleanup during vector index changes must be safe to retry."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.vector.vdbs.qdrant import QdrantVectorDatabase


def _adapter():
    adapter = QdrantVectorDatabase.__new__(QdrantVectorDatabase)
    adapter.ap = SimpleNamespace(logger=Mock())
    adapter.client = AsyncMock()
    adapter._collections = {'library'}
    return adapter


@pytest.mark.asyncio
async def test_delete_collection_is_idempotent_when_already_removed():
    adapter = _adapter()
    adapter.client.collection_exists.side_effect = [True, False]
    adapter.client.delete_collection.return_value = True
    await adapter.delete_collection('library')
    await adapter.delete_collection('library')
    adapter.client.delete_collection.assert_awaited_once_with('library')
    assert 'library' not in adapter._collections


@pytest.mark.asyncio
async def test_delete_collection_propagates_timeout_and_rechecks_on_retry():
    adapter = _adapter()
    adapter.client.collection_exists.side_effect = [True, False]
    adapter.client.delete_collection.side_effect = TimeoutError('delete timed out')
    with pytest.raises(TimeoutError, match='delete timed out'):
        await adapter.delete_collection('library')
    assert 'library' not in adapter._collections
    await adapter.delete_collection('library')
    adapter.client.delete_collection.assert_awaited_once_with('library')


@pytest.mark.asyncio
async def test_delete_collection_rejects_unconfirmed_deletion():
    adapter = _adapter()
    adapter.client.collection_exists.return_value = True
    adapter.client.delete_collection.return_value = False
    with pytest.raises(RuntimeError, match='did not confirm'):
        await adapter.delete_collection('library')
