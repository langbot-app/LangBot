"""Run synchronous local embedding backends without blocking Core's event loop."""

import asyncio
from concurrent.futures import ThreadPoolExecutor


# First inference may load or download a model into shared backend caches.
# Preserve the existing serialization, including when an awaiter cancels.
_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix='langbot-local-embedding')


def _embed(embedder, texts):
    vectors = embedder(texts)
    if isinstance(vectors, list):
        return [item.tolist() if hasattr(item, 'tolist') else item for item in vectors]
    return vectors.tolist() if hasattr(vectors, 'tolist') else vectors


async def run_local_embedding(embedder, texts):
    return await asyncio.get_running_loop().run_in_executor(_WORKER, _embed, embedder, texts)
