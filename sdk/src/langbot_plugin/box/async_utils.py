"""Cancellation policies for Box operations that outlive their caller."""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, TypeVar

_T = TypeVar("_T")


async def wait_shielded_completion(
    task: asyncio.Future,
    *,
    on_cancel: Callable[[], None] | None = None,
) -> asyncio.CancelledError | None:
    """Report interruption separately so startup can retire a late session."""
    interrupted = None
    while not task.done():
        try:
            # wait never cancels the child or installs shield's Python 3.14
            # exception logger. The owner must inspect the result itself.
            await asyncio.wait({task})
        except asyncio.CancelledError as exc:
            interrupted = exc
            if on_cancel is not None:
                on_cancel()
    return interrupted


async def await_shielded_deferred_cancel(operation: Awaitable[_T]) -> _T:
    """Drain the operation under repeated cancellation. Caller cancellation wins."""
    task = asyncio.ensure_future(operation)
    interrupted = await wait_shielded_completion(task)
    if interrupted is not None:
        if not task.cancelled():
            task.exception()
        raise interrupted
    return task.result()


_background: set[asyncio.Future] = set()


def _consume_detached(task: asyncio.Future) -> None:
    _background.discard(task)
    if not task.cancelled():
        task.exception()


async def await_shielded_background_detach(operation: Awaitable[_T]) -> _T:
    """Return on cancellation, retaining the child and consuming late failures."""
    return await _wait_or_detach(operation, timeout=None)


async def await_shielded_bounded_cleanup(
    operation: Awaitable[_T], *, timeout: float
) -> _T:
    """Bound the wait, leaving cleanup running on timeout or cancellation."""
    return await _wait_or_detach(operation, timeout=timeout)


async def _wait_or_detach(operation: Awaitable[_T], *, timeout: float | None) -> _T:
    task = asyncio.ensure_future(operation)
    if task.done():
        return task.result()
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            raise asyncio.TimeoutError
    except (asyncio.CancelledError, asyncio.TimeoutError):
        _background.add(task)
        task.add_done_callback(_consume_detached)
        raise
    return task.result()
