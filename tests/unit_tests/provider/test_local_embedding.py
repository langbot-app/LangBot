import asyncio
import gc
import threading
import weakref
from types import SimpleNamespace

import pytest

from langbot.pkg.provider.modelmgr.requesters.chromaembed import ChromaEmbedding
from langbot.pkg.provider.modelmgr.requesters.seekdbembed import SeekDBEmbedding
from langbot.pkg.utils.bounded_executor import BlockingWorkCapacityError


@pytest.mark.asyncio
@pytest.mark.parametrize('requester_type', [ChromaEmbedding, SeekDBEmbedding])
async def test_embedding_does_not_block_the_event_loop(requester_type, runtime_embedding_model):
    requester = requester_type.__new__(requester_type)
    loop = asyncio.get_running_loop()
    heartbeat = threading.Event()
    progress = []

    def embed(texts):
        loop.call_soon_threadsafe(heartbeat.set)
        progress.append(heartbeat.wait(2))
        return [[float(len(text))] for text in texts]

    requester._embedding_function = embed
    vectors = await requester.invoke_embedding(runtime_embedding_model, ['one', 'four'])
    assert vectors == [[3.0], [4.0]]
    assert progress == [True], 'embedding stopped the async Core loop'


@pytest.mark.asyncio
@pytest.mark.parametrize('requester_type', [ChromaEmbedding, SeekDBEmbedding])
async def test_local_embedding_preserves_backend_error(requester_type, runtime_embedding_model):
    from langbot.pkg.provider.modelmgr.errors import RequesterError

    requester = requester_type.__new__(requester_type)

    def unavailable(_texts):
        raise RuntimeError('fake local model unavailable')

    requester._embedding_function = unavailable
    with pytest.raises(RequesterError, match='fake local model unavailable'):
        await requester.invoke_embedding(runtime_embedding_model, ['one'])


def _model(workspace):
    return SimpleNamespace(execution_context=SimpleNamespace(workspace_uuid=workspace))


@pytest.mark.asyncio
async def test_cancelled_embeddings_stay_bounded_until_the_worker_drains():
    class Texts(list):
        pass

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    calls = []

    def embed(texts):
        calls.append(texts[0])
        if texts == ['first']:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(10)
            calls.append('finished')
        return [[1.0]]

    chroma = ChromaEmbedding(None, {})
    seekdb = SeekDBEmbedding(None, {})
    chroma._embedding_function = seekdb._embedding_function = embed
    first = asyncio.create_task(chroma.invoke_embedding(_model('a'), ['first']))
    refs = []

    async def submit_and_cancel():
        texts = Texts(['cancelled'])
        refs.append(weakref.ref(texts))
        task = asyncio.create_task(seekdb.invoke_embedding(_model('a'), texts))
        await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except BlockingWorkCapacityError as exc:
            assert exc.scope == 'a'
            return False
        except asyncio.CancelledError:
            return True
        pytest.fail('queued inference ran while the worker was busy')

    try:
        await asyncio.wait_for(started.wait(), 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        admitted = [await submit_and_cancel() for _ in range(256)]
        await asyncio.sleep(0)
        gc.collect()
        alive = sum(ref() is not None for ref in refs)
        assert alive <= 3, f'{alive} cancelled inputs retained'
        assert sum(admitted) == 3
        with pytest.raises(BlockingWorkCapacityError):
            await asyncio.wait_for(chroma.invoke_embedding(_model('a'), ['full']), 1)
        other = asyncio.create_task(seekdb.invoke_embedding(_model('b'), ['other']))
        await asyncio.sleep(0)
        assert not other.done()
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)

    assert await asyncio.wait_for(other, 5) == [[1.0]]
    assert calls == ['first', 'finished', 'other']
    assert await chroma.invoke_embedding(_model('a'), ['again']) == [[1.0]]


@pytest.mark.asyncio
async def test_local_embedding_global_capacity_across_workspaces():
    release = threading.Event()
    requester = ChromaEmbedding(None, {})

    def embed(_texts):
        assert release.wait(10)
        return [[1.0]]

    requester._embedding_function = embed
    tasks = [asyncio.create_task(requester.invoke_embedding(_model(str(i)), ['test'])) for i in range(129)]
    try:
        await asyncio.sleep(0)
        with pytest.raises(BlockingWorkCapacityError) as error:
            await asyncio.wait_for(requester.invoke_embedding(_model('overflow'), ['extra']), 1)
        assert error.value.scope == 'overflow'
    finally:
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    assert results == [[[1.0]]] * len(tasks)
