import asyncio
import threading

import pytest

from langbot.pkg.provider.modelmgr.requesters.chromaembed import ChromaEmbedding
from langbot.pkg.provider.modelmgr.requesters.seekdbembed import SeekDBEmbedding


@pytest.mark.asyncio
@pytest.mark.parametrize('requester_type', [ChromaEmbedding, SeekDBEmbedding])
async def test_embedding_does_not_block_the_event_loop(requester_type):
    requester = requester_type.__new__(requester_type)
    loop = asyncio.get_running_loop()
    heartbeat = threading.Event()
    progress = []

    def embed(texts):
        loop.call_soon_threadsafe(heartbeat.set)
        progress.append(heartbeat.wait(2))
        return [[float(len(text))] for text in texts]

    requester._embedding_function = embed
    vectors = await requester.invoke_embedding(None, ['one', 'four'])
    assert vectors == [[3.0], [4.0]]
    assert progress == [True], 'embedding stopped the async Core loop'


@pytest.mark.asyncio
@pytest.mark.parametrize('requester_type', [ChromaEmbedding, SeekDBEmbedding])
async def test_local_embedding_preserves_backend_error(requester_type):
    from langbot.pkg.provider.modelmgr.errors import RequesterError

    requester = requester_type.__new__(requester_type)

    def unavailable(_texts):
        raise RuntimeError('fake local model unavailable')

    requester._embedding_function = unavailable
    with pytest.raises(RequesterError, match='fake local model unavailable'):
        await requester.invoke_embedding(None, ['one'])
