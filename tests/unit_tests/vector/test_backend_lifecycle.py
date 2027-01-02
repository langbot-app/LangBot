"""A cancelled caller cannot own the lifetime of the vector database."""

import asyncio
import logging
import threading
from types import SimpleNamespace

import pytest

from langbot.pkg.vector.mgr import VectorDBManager
from langbot.pkg.vector.vdbs import chroma


@pytest.mark.parametrize('next_step', ['shutdown', 'retry', 'capabilities'])
def test_cancelled_first_use_leaves_no_open_database(monkeypatch, next_step):
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'vdb': {'use': 'chroma'}}), logger=logging.getLogger(__name__)
    )
    manager = VectorDBManager(app)
    opened = []
    release = threading.Event()

    async def exercise():
        loop = asyncio.get_running_loop()
        starting = asyncio.Event()

        class Backend:
            supports_chunk_reuse = True

            def __init__(self, app):
                opened.append(self)
                self.closes = 0
                loop.call_soon_threadsafe(starting.set)
                assert release.wait(5), 'constructor stalled'

            def supported_search_types(self):
                return []

            async def close(self):
                self.closes += 1

        monkeypatch.setattr(chroma, 'ChromaVectorDatabase', Backend)
        first = asyncio.create_task(manager.initialize())
        try:
            await asyncio.wait_for(starting.wait(), timeout=2)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            if next_step == 'capabilities':
                joining = asyncio.Event()

                def discover():
                    loop.call_soon_threadsafe(joining.set)
                    return manager.get_supported_search_types()

                operation = loop.run_in_executor(None, discover)
                await asyncio.wait_for(joining.wait(), timeout=2)
            else:
                operation = asyncio.create_task(manager.initialize() if next_step == 'retry' else manager.shutdown())
                await asyncio.sleep(0)  # Enter the operation while the constructor is still blocked.
        finally:
            release.set()
        await operation
        if next_step != 'shutdown':
            assert await manager.supports_chunk_reuse()
            await manager.shutdown()

    # Wait for the worker to exit even if its original waiter was cancelled.
    asyncio.run(exercise())
    assert len(opened) == 1
    assert opened[0].closes == 1
    assert manager.vector_db is None
