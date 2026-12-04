from __future__ import annotations

import asyncio
import os
import shutil

from ...core import app
from ...utils import bounded_executor
from .. import provider


LOCAL_STORAGE_PATH = os.path.join('data', 'storage')


def _safe_resolve(base: str, key: str) -> str:
    """Resolve *key* under *base* and require a strict descendant of *base*."""
    if not isinstance(key, str) or not key or '\x00' in key:
        raise ValueError('Storage key must be a non-empty path without NUL bytes')

    resolved = os.path.realpath(os.path.join(base, key))
    canonical_base = os.path.realpath(base)
    if not resolved.startswith(canonical_base + os.sep):
        raise ValueError(f'Path traversal detected: key {key!r} resolves outside storage root')
    return resolved


def _write_file(path: str, value: bytes) -> None:
    with open(path, 'wb') as file:
        file.write(value)


def _read_file(path: str, max_bytes: int) -> bytes:
    with open(path, 'rb') as file:
        return file.read(max_bytes + 1)


class LocalStorageProvider(provider.StorageProvider):
    def __init__(self, ap: app.Application):
        super().__init__(ap)
        if not os.path.exists(LOCAL_STORAGE_PATH):
            os.makedirs(LOCAL_STORAGE_PATH)

    async def save(
        self,
        key: str,
        value: bytes,
    ):
        resolved = await asyncio.to_thread(_safe_resolve, LOCAL_STORAGE_PATH, key)
        parent = os.path.dirname(resolved)
        await bounded_executor.run_blocking_atomic(os.makedirs, parent, exist_ok=True)
        await bounded_executor.run_blocking_atomic(_write_file, resolved, value)

    async def load(
        self,
        key: str,
    ) -> bytes:
        return await self.load_bounded(key, max_bytes=provider.HARD_MAX_STORAGE_OBJECT_BYTES)

    async def load_bounded(
        self,
        key: str,
        *,
        max_bytes: int,
    ) -> bytes:
        max_bytes = provider.normalize_read_limit(max_bytes)
        resolved = await asyncio.to_thread(_safe_resolve, LOCAL_STORAGE_PATH, key)
        value = await bounded_executor.run_blocking_atomic(_read_file, resolved, max_bytes)
        if len(value) > max_bytes:
            raise ValueError(f'Storage object exceeds the {max_bytes}-byte read limit')
        return value

    async def exists(
        self,
        key: str,
    ) -> bool:
        resolved = await asyncio.to_thread(_safe_resolve, LOCAL_STORAGE_PATH, key)
        return await bounded_executor.run_blocking_atomic(os.path.exists, resolved)

    async def delete(
        self,
        key: str,
    ):
        resolved = await asyncio.to_thread(_safe_resolve, LOCAL_STORAGE_PATH, key)
        await bounded_executor.run_blocking_atomic(os.remove, resolved)

    async def size(
        self,
        key: str,
    ) -> int:
        resolved = await asyncio.to_thread(_safe_resolve, LOCAL_STORAGE_PATH, key)
        return await bounded_executor.run_blocking_atomic(os.path.getsize, resolved)

    async def delete_dir_recursive(
        self,
        dir_path: str,
    ):
        resolved = await asyncio.to_thread(
            _safe_resolve,
            LOCAL_STORAGE_PATH,
            dir_path,
        )
        if await bounded_executor.run_blocking_atomic(os.path.exists, resolved):
            await bounded_executor.run_blocking_atomic(shutil.rmtree, resolved)
