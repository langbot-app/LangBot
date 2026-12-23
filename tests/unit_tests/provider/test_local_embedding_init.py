"""Exercise both local requesters without importing model runtimes or downloading models."""

import asyncio
import builtins
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from langbot.pkg.provider.modelmgr.requesters.chromaembed import ChromaEmbedding
from langbot.pkg.provider.modelmgr.requesters.seekdbembed import SeekDBEmbedding


def mock_backend(monkeypatch, cls):
    module = 'chromadb.utils' if cls is ChromaEmbedding else 'pyseekdb'
    factory = Mock()
    fake = SimpleNamespace(
        embedding_functions=SimpleNamespace(DefaultEmbeddingFunction=factory),
        get_default_embedding_function=factory,
    )
    real_import = builtins.__import__
    imported = Mock()

    def import_backend(name, *args, **kwargs):
        if name == module:
            imported(threading.get_ident())
            return fake
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', import_backend)
    return cls(ap=None, config={}), factory, imported


@pytest.fixture(params=[ChromaEmbedding, SeekDBEmbedding])
def backend(request, monkeypatch):
    return mock_backend(monkeypatch, request.param)


@pytest.mark.asyncio
async def test_import_and_construction_allow_loop_progress(backend, runtime_embedding_model):
    requester, factory, imported = backend
    loop = asyncio.get_running_loop()
    heartbeat = threading.Event()

    def build():
        loop.call_soon_threadsafe(heartbeat.set)
        assert heartbeat.wait(2), 'embedding initialization blocked the event loop'
        return lambda texts: [[float(len(text))] for text in texts]

    factory.side_effect = build
    vectors = await requester.invoke_embedding(runtime_embedding_model, ['a', 'abc'])
    assert vectors == [[1.0], [3.0]]
    imported.assert_called_once()
    assert imported.call_args.args[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_restart_initialization(backend):
    requester, factory, _ = backend
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    embedder = object()

    def build():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return embedder

    factory.side_effect = build
    first = asyncio.create_task(requester.initialize())
    try:
        await asyncio.wait_for(started.wait(), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 2)
        others = [asyncio.create_task(requester.initialize()) for _ in range(3)]
        await asyncio.sleep(0)
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
    await asyncio.gather(*others)
    await requester.initialize()
    assert requester._embedding_function is embedder
    factory.assert_called_once_with()


@pytest.mark.asyncio
async def test_concurrent_failure_is_shared_and_retry_succeeds(backend):
    requester, factory, _ = backend
    error = RuntimeError('model initialization failed')
    embedder = object()
    factory.side_effect = [error, embedder]
    outcomes = await asyncio.gather(requester.initialize(), requester.initialize(), return_exceptions=True)
    assert outcomes == [error, error]
    assert requester._embedding_function is None
    await requester.initialize()
    assert requester._embedding_function is embedder
    assert factory.call_count == 2


@pytest.mark.asyncio
async def test_seekdb_default_is_constructed_once_across_requesters(monkeypatch):
    # Mirror pyseekdb's check-then-create getter with a slow first construction.
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    singleton = None

    def get_default():
        nonlocal singleton
        if singleton is None:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            singleton = object()
        return singleton

    second_import = asyncio.Event()
    first, factory, imported = mock_backend(monkeypatch, SeekDBEmbedding)
    factory.side_effect = get_default
    second = SeekDBEmbedding(None, {})
    tasks = [asyncio.create_task(first.initialize())]
    try:
        await asyncio.wait_for(started.wait(), 2)
        imported.side_effect = lambda _: loop.call_soon_threadsafe(second_import.set)
        tasks.append(asyncio.create_task(second.initialize()))
        await asyncio.wait_for(second_import.wait(), 2)
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert first._embedding_function is second._embedding_function is singleton
