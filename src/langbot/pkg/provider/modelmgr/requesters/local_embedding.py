"""Run synchronous local embedding backends without blocking Core's event loop."""

import asyncio
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from ....utils.bounded_executor import DEFAULT_MAX_INFLIGHT_PER_SCOPE, DEFAULT_MAX_PENDING, BlockingWorkCapacityError


# First inference may load or download a model into shared backend caches.
# Preserve the existing serialization, including when an awaiter cancels.
_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix='langbot-local-embedding')
_lock = threading.Lock()
_inflight: Counter[str] = Counter()


def _embed(embedder, texts):
    vectors = embedder(texts)
    if isinstance(vectors, list):
        return [item.tolist() if hasattr(item, 'tolist') else item for item in vectors]
    return vectors.tolist() if hasattr(vectors, 'tolist') else vectors


async def run_local_embedding(embedder, texts, workspace_uuid: str):
    cancelled = threading.Event()

    def run():
        if not cancelled.is_set():
            return _embed(embedder, texts)

    def release(_):
        with _lock:
            _inflight[workspace_uuid] -= 1
            if not _inflight[workspace_uuid]:
                del _inflight[workspace_uuid]

    with _lock:
        if _inflight.total() >= 1 + DEFAULT_MAX_PENDING:
            raise BlockingWorkCapacityError('Local embedding capacity reached', scope=workspace_uuid)
        if _inflight[workspace_uuid] >= DEFAULT_MAX_INFLIGHT_PER_SCOPE:
            raise BlockingWorkCapacityError('Workspace local embedding capacity reached', scope=workspace_uuid)
        work = _WORKER.submit(run)
        _inflight[workspace_uuid] += 1

    # Cancelling a queued Future releases its callbacks but leaves its inputs in
    # the executor queue. Keep the slot until the worker actually drains the item.
    work.add_done_callback(release)
    result = asyncio.wrap_future(work)
    try:
        return await asyncio.shield(result)
    except asyncio.CancelledError:
        cancelled.set()
        # An already running backend may still fail after its caller has left.
        result.add_done_callback(lambda done: done.exception())
        raise
